"""書き出し (M4): 切り出し + 枠 + 下余白 + 撮影情報 + 透かし + GPS/機材情報の除去。原本は変更しない。"""
from __future__ import annotations

import base64
import io
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import raw_utils

# 透かし画像 (data URL) のデコード後サイズガード。フロント側 (index.html
# WM_IMAGE_MAX_BYTES) にも同じ目安の上限があるが、APIを直接叩かれた場合の
# 保険としてサーバ側でも掛ける
WATERMARK_IMAGE_MAX_BYTES = 8 * 1024 * 1024
WATERMARK_IMAGE_MAX_PIXELS = 40_000_000  # ~40MP

# 透かし用フォント選択肢。id は UI の <select> と対応し、label は
# GET /api/export/options 経由でフロントに渡す (一覧の一元管理)。
# Dockerイメージに fonts-noto-cjk (+ fonts-noto-cjk-extra) をaptで導入する
# 前提のLinuxパス。旧app2/photofinderはWindows標準搭載フォント
# (C:\Windows\Fonts\...) を直接参照していたが、配布がDocker専用になり
# 存在しないパスを黙って踏んで _load_font() がビットマップ既定フォント
# (CJKグリフ無し、日本語が豆腐文字になる) にフォールバックしていた
NOTO_DIR = Path("/usr/share/fonts/opentype/noto")
# fonts-mplus (OFL-1.1、docs/third-party-notices.md参照) — Noto CJKと違い本物の
# 太字面を9ウェイト持つファミリーだが、既存パターンに合わせてRegular/Boldのみ収録
MPLUS_DIR = Path("/usr/share/fonts/opentype/mplus")
FONTS: dict[str, dict] = {
    "gothic": {"label": "ゴシック体（Noto Sans JP）",
               "path": str(NOTO_DIR / "NotoSansCJK-Regular.ttc")},
    "gothic-bold": {"label": "ゴシック体 太字（Noto Sans JP Bold）",
                    "path": str(NOTO_DIR / "NotoSansCJK-Bold.ttc")},
    "mincho": {"label": "明朝体（Noto Serif JP）",
               "path": str(NOTO_DIR / "NotoSerifCJK-Regular.ttc")},
    "mincho-bold": {"label": "明朝体 太字（Noto Serif JP Bold）",
                    "path": str(NOTO_DIR / "NotoSerifCJK-Bold.ttc")},
    "mplus": {"label": "M+ 1（丸みのあるゴシック）",
              "path": str(MPLUS_DIR / "Mplus1-Regular.otf")},
    "mplus-bold": {"label": "M+ 1 太字",
                   "path": str(MPLUS_DIR / "Mplus1-Bold.otf")},
}
DEFAULT_FONT = "gothic"

# 3x3 配置 (中央は写真本体と重なるため対象外)
POSITIONS = (
    "top-left", "top", "top-right",
    "left", "right",
    "bottom-left", "bottom", "bottom-right",
)


def _load_font(size: int, font_key: str | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    order = [font_key, *FONTS] if font_key in FONTS else list(FONTS)
    for key in dict.fromkeys(order):  # 重複除去しつつ順序維持
        try:
            # Noto Sans/Serif CJK の .ttc は地域別フェイスを1ファイルに同梱しており、
            # index省略時の既定 (0) が日本語フェイスを指す構成になっている
            # (Debian/Ubuntu fonts-noto-cjk パッケージでの配置)。要実機確認
            return ImageFont.truetype(FONTS[key]["path"], size)
        except OSError:
            continue
    return ImageFont.load_default()


# 長辺指定の上限。拡大を許可するため、誤って巨大な値を渡すとメモリを食う。
# 原寸 (max_edge=None) はこの制限の対象外
MAX_EDGE_LIMIT = 16384

# 枠の太さと、写真の下に足す余白（書き出し画像のピクセル）。
# index.html の FRAME_WIDTH_MAX / MARGIN_WIDTH_MAX と同じ。
FRAME_WIDTH_MAX = 400
MARGIN_WIDTH_MAX = 400


class ExportRequestError(ValueError):
    """書き出しパラメータが不正。API では 422 にする。"""


def _parse_band(raw, name: str, limit: int) -> dict | None:
    """{"width": px, "color": "#RRGGBB"} を検証する。無し、または幅 0 は None。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ExportRequestError(f"{name} must be an object")
    width = raw.get("width", 0)
    if isinstance(width, bool) or isinstance(width, float) and not width.is_integer():
        raise ExportRequestError(f"{name}.width must be an integer")
    if not isinstance(width, (int, float)):
        raise ExportRequestError(f"{name}.width must be an integer")
    width = int(width)
    if not (0 <= width <= limit):
        raise ExportRequestError(f"{name}.width must be 0..{limit}")
    if width == 0:
        return None
    color = raw.get("color") or "#ffffff"
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        raise ExportRequestError(f"{name}.color must be #RRGGBB")
    return {"width": width, "color": "#" + color[1:].lower()}


def parse_frame(raw) -> dict | None:
    """枠。無し、または幅 0 は None。"""
    return _parse_band(raw, "frame", FRAME_WIDTH_MAX)


def parse_margin(raw) -> dict | None:
    """写真の下の余白。無し、または幅 0 は None。枠の内側に足す。"""
    return _parse_band(raw, "margin", MARGIN_WIDTH_MAX)


def align_margin_color(frame: dict | None, margin: dict | None) -> dict | None:
    """縁があるとき、余白の色を縁に合わせる。余白が無いときは None。"""
    if margin is None:
        return None
    if frame:
        return {**margin, "color": frame["color"]}
    return margin


# 撮影情報。記録する項目名の順。画面の段組みは INFO_LINE_GROUPS。
INFO_FIELDS = (
    "date", "camera", "lens", "focal", "aperture", "shutter", "iso", "software",
)
# 上段は太字、中段と下段は同じ書体の細い文字。空の段は詰める。
# index.html の INFO_LINE_GROUPS と同じ並び。
INFO_LINE_GROUPS = (
    ("bold", ("camera", "lens")),
    ("regular", ("focal", "aperture", "shutter", "iso", "software")),
    ("regular", ("date",)),
)
# 書体。太さは段で決まるので、太字面は選択肢にしない。
INFO_FONTS = ("gothic", "mincho", "mplus")
# この太さ未満の帯には文字を置かない。index.html の INFO_MIN_BAND と同じ。
INFO_MIN_BAND = 16
# 帯の中で縮めるときの下限。3段でも細い帯に収める。index.html の INFO_FONT_MIN と同じ。
INFO_FONT_MIN = 4
# 行間は文字サイズに対する割合。index.html の INFO_LINE_GAP と同じ。
INFO_LINE_GAP = 0.16
# 中段と下段は、帯の色へこの割合だけ寄せて上段より薄くする。index.html の INFO_INK_SOFT と同じ。
INFO_INK_SOFT = 0.42
_INFO_SEP = " · "


def parse_info(raw) -> dict | None:
    """{"fields": [...], "place": "margin"|"frame", "font": "gothic"}。項目が空なら None。

    place を省いたときは余白。font を省いたときはゴシック。
    未知の項目、場所、書体は拒否する。項目の並びは INFO_FIELDS。
    文字を置く範囲は幅で決まる。余白があるときは余白と下の枠の全体。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ExportRequestError("info must be an object")
    fields = raw.get("fields")
    if fields is None or fields == []:
        return None
    if not isinstance(fields, list):
        raise ExportRequestError("info.fields must be a list")
    chosen: set[str] = set()
    for item in fields:
        if not isinstance(item, str) or item not in INFO_FIELDS:
            raise ExportRequestError("info.fields has an unknown name")
        chosen.add(item)
    if not chosen:
        return None
    place = raw.get("place", "margin")
    if place not in ("margin", "frame"):
        raise ExportRequestError("info.place must be margin or frame")
    font = raw.get("font", DEFAULT_FONT)
    if font in (None, ""):
        font = DEFAULT_FONT
    if not isinstance(font, str) or font not in INFO_FONTS:
        raise ExportRequestError("info.font must be gothic, mincho, or mplus")
    return {
        "fields": [name for name in INFO_FIELDS if name in chosen],
        "place": place,
        "font": font,
    }


def _collapse(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _format_date(value) -> str | None:
    match = re.search(r"(\d{4})[:\-/](\d{2})[:\-/](\d{2})", str(value or ""))
    if not match:
        return None
    return f"{match.group(1)}.{match.group(2)}.{match.group(3)}"


def _format_camera(make, model) -> str | None:
    make_s = _collapse(make)
    model_s = _collapse(model)
    if make_s and model_s:
        if model_s.lower().startswith(make_s.lower()):
            return model_s
        return f"{make_s} {model_s}"
    return model_s or make_s or None


def _format_number(value) -> str | None:
    if isinstance(value, str):
        value = _collapse(value)
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if abs(number - round(number)) < 1e-3:
        return str(int(round(number)))
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _format_focal(value) -> str | None:
    if isinstance(value, str):
        text = _collapse(value)
        if text.lower().endswith("mm"):
            number = _format_number(text[:-2])
            return f"{number}mm" if number else None
    number = _format_number(value)
    return f"{number}mm" if number else None


def _format_aperture(value) -> str | None:
    if isinstance(value, str):
        text = _collapse(value)
        match = re.fullmatch(r"[fF]/?\s*(\d+(?:\.\d+)?)", text)
        if match:
            number = _format_number(match.group(1))
            return f"f/{number}" if number else None
    number = _format_number(value)
    return f"f/{number}" if number else None


def _format_shutter_caption(value) -> str | None:
    text = _collapse(value)
    if not text:
        return None
    if "/" in text or text.endswith("s") or text.endswith("秒"):
        return text
    return text + "s"


def _format_iso(value) -> str | None:
    text = _collapse(value)
    if not text:
        return None
    if text.upper().startswith("ISO"):
        rest = text[3:].strip()
        number = _format_number(rest)
        return f"ISO {number}" if number else None
    number = _format_number(text)
    return f"ISO {number}" if number else None


def _format_software(value) -> str | None:
    text = _collapse(value)
    if not text:
        return None
    if len(text) > 80:
        text = text[:80].rstrip()
    return text or None


def _first(raw: dict, *keys):
    for key in keys:
        if raw.get(key) not in (None, ""):
            return raw.get(key)
    return None


def format_export_facts(raw: dict | None) -> dict[str, str]:
    """撮影情報を、画面とファイルで同じ文字列にする。値が無い項目は入れない。"""
    raw = raw or {}
    parts = {
        "date": _format_date(_first(raw, "taken_at", "date")),
        "camera": _format_camera(_first(raw, "make", "camera_make"), _first(raw, "model", "camera_model")),
        "lens": _collapse(_first(raw, "lens", "lens_model")) or None,
        "focal": _format_focal(_first(raw, "focal", "focal_length_mm")),
        "aperture": _format_aperture(_first(raw, "f", "f_number", "aperture")),
        "shutter": _format_shutter_caption(_first(raw, "ss", "shutter_speed", "shutter")),
        "iso": _format_iso(raw.get("iso")),
        "software": _format_software(raw.get("software")),
    }
    return {key: value for key, value in parts.items() if value}


def caption_from_info(facts: dict | None, info: dict | None) -> list[dict] | None:
    """選んだ項目を3段に分ける。値が一つも無ければ None。

    各段は {"text", "weight"}。weight は bold か regular。
    中の並びは INFO_LINE_GROUPS。空の段は省く。
    """
    if not info or not facts:
        return None
    chosen = set(info.get("fields") or [])
    lines = []
    for weight, names in INFO_LINE_GROUPS:
        parts = [facts[name] for name in names if name in chosen and facts.get(name)]
        if parts:
            lines.append({"text": _INFO_SEP.join(parts), "weight": weight})
    return lines or None


def _info_font_keys(font_key: str | None) -> tuple[str, str]:
    """(細字の id, 太字の id)。未知の書体はゴシック。"""
    family = font_key if font_key in INFO_FONTS else DEFAULT_FONT
    if family not in INFO_FONTS:
        family = "gothic"
    return family, f"{family}-bold"


def caption_band_height(frame_w: int, margin_w: int) -> int | None:
    """文字を置く帯の高さ。余白があるときは余白と下の枠を足す。

    足した高さが INFO_MIN_BAND 未満なら None。index.html の captionBandHeight と同じ。
    """
    band = (margin_w + frame_w) if margin_w > 0 else frame_w
    if band < INFO_MIN_BAND:
        return None
    return band


def _caption_ink(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """帯の明るさから文字色を決める。index.html の captionInk と同じ閾値。"""
    r, g, b = rgb
    y = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
    return (20, 20, 20) if y > 0.6 else (245, 245, 245)


def _blend_ink(
    ink: tuple[int, int, int], band: tuple[int, int, int], toward_band: float,
) -> tuple[int, int, int]:
    """ink を band へ toward_band だけ寄せる。中段と下段を上段より薄く見せる。"""
    keep = 1 - toward_band
    return tuple(
        int(round(ink[i] * keep + band[i] * toward_band)) for i in range(3)
    )


def _caption_rect(img: Image.Image, frame_w: int, margin_w: int):
    """写真より下の帯。余白があるときは左右の枠と下の枠も含めた全体。"""
    band = caption_band_height(frame_w, margin_w)
    if band is None:
        return None
    return 0, img.height - band, img.width, band


def _caption_layout(draw: ImageDraw.ImageDraw, lines: list[dict], fonts: dict, size: int):
    """各行の bbox。戻り値は (dims, gap, total_h, max_w)。"""
    dims = []
    for line in lines:
        font = fonts["bold" if line["weight"] == "bold" else "regular"]
        bbox = draw.textbbox((0, 0), line["text"], font=font)
        dims.append((bbox[2] - bbox[0], bbox[3] - bbox[1], bbox, font))
    gap = max(1, round(size * INFO_LINE_GAP)) if len(lines) > 1 else 0
    total_h = sum(item[1] for item in dims) + gap * (len(lines) - 1)
    max_w = max(item[0] for item in dims)
    return dims, gap, total_h, max_w


def _paint_caption(
    img: Image.Image, lines: list[dict], frame_w: int, margin_w: int,
    frame: dict | None, margin: dict | None, font_key: str | None = None,
) -> Image.Image:
    """3段を写真の下へ収める。余白があるときは枠の下まで含める。大きさは変えない。

    上段は太字で帯から決めた文字色。中段と下段は同じ書体の細字で、帯の色へ寄せて薄くする。
    """
    if not lines:
        return img
    lines = [line for line in lines if line.get("text")]
    if not lines:
        return img
    rect = _caption_rect(img, frame_w, margin_w)
    if rect is None:
        return img
    x, y, w, h = rect
    if w < 8 or h < INFO_MIN_BAND:
        return img
    pad_x = max(6, round(w * 0.03))
    pad_y = max(2, round(h * 0.12))
    inner_w = w - 2 * pad_x
    inner_h = h - 2 * pad_y
    if inner_w < 8 or inner_h < 8:
        return img
    if frame_w > 0 and frame:
        fill = _frame_rgb(frame["color"])
    elif margin:
        fill = _frame_rgb(margin["color"])
    else:
        fill = (255, 255, 255)
    regular_key, bold_key = _info_font_keys(font_key)
    band = img.crop((x, y, x + w, y + h))
    draw = ImageDraw.Draw(band)

    def fonts_at(size: int) -> dict:
        return {
            "bold": _load_font(size, bold_key),
            "regular": _load_font(size, regular_key),
        }

    hi = max(INFO_FONT_MIN, round(inner_h * 0.92))
    best = None
    lo = INFO_FONT_MIN
    while lo <= hi:
        mid = (lo + hi) // 2
        laid = _caption_layout(draw, lines, fonts_at(mid), mid)
        if laid[3] <= inner_w and laid[2] <= inner_h:
            best = laid
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        best = _caption_layout(draw, lines, fonts_at(INFO_FONT_MIN), INFO_FONT_MIN)
    dims, gap, total_h, _max_w = best
    ink = _caption_ink(fill)
    soft = _blend_ink(ink, fill, INFO_INK_SOFT)
    y_cursor = (h - total_h) / 2
    for line, (tw, _th, bbox, font) in zip(lines, dims):
        color = ink if line["weight"] == "bold" else soft
        tx = (w - tw) / 2 - bbox[0]
        ty = y_cursor - bbox[1]
        draw.text((tx, ty), line["text"], font=font, fill=color)
        y_cursor += _th + gap
    img.paste(band, (x, y))
    return img


def frame_width_for(
    src_w: int, src_h: int, max_edge: int | None, requested: int,
) -> int:
    """各辺の枠幅。0 は枠なし。

    index.html の frameWidthFor と同じ手順（round は偶数丸め）。
    長辺指定があるときは、枠を足したあとの長辺が max_edge になる範囲で、
    中の写真の短辺の半分まで。原寸のときは切り出し後の短辺の半分まで。
    """
    if requested <= 0 or src_w <= 0 or src_h <= 0:
        return 0
    f = min(FRAME_WIDTH_MAX, int(requested))
    long = max(src_w, src_h)
    short = min(src_w, src_h)
    if max_edge:
        f = min(f, (int(max_edge) - 1) // 2)
        while f > 0:
            photo_long = int(max_edge) - 2 * f
            photo_short = max(1, round(short * photo_long / long))
            if 2 * f <= photo_short:
                break
            f -= 1
        return f
    return min(f, short // 2)


def _place_width(src_w: int, src_h: int, long_edge: int, frame_w: int, margin_w: int):
    photo_w = long_edge - 2 * frame_w
    if photo_w < 1:
        return None
    photo_h = max(1, round(src_h * photo_w / src_w))
    if photo_h + 2 * frame_w + margin_w <= long_edge:
        return photo_w, photo_h
    return None


def _place_height(src_w: int, src_h: int, long_edge: int, frame_w: int, margin_w: int):
    photo_h = long_edge - 2 * frame_w - margin_w
    if photo_h < 1:
        return None
    photo_w = max(1, round(src_w * photo_h / src_h))
    if photo_w + 2 * frame_w <= long_edge:
        return photo_w, photo_h
    return None


def export_layout(
    src_w: int, src_h: int, max_edge: int | None, frame_requested: int, margin_requested: int = 0,
) -> tuple[int, int, int, int]:
    """枠と下余白を足す前の写真サイズと、実際に使う太さ。

    戻り値は (content_w, content_h, frame_w, margin_w)。
    余白は写真の下、枠の内側。長辺指定があるときは、枠と余白を含んだ
    ファイルの長辺が max_edge になる。原寸のときはその分だけファイルが大きくなる。
    index.html の exportLayout と同じ手順（round は偶数丸め）。
    """
    if src_w <= 0 or src_h <= 0:
        return 0, 0, 0, 0
    margin_requested = min(MARGIN_WIDTH_MAX, max(0, int(margin_requested or 0)))
    if margin_requested <= 0:
        content_w, content_h, frame_w = framed_content_size(
            src_w, src_h, max_edge, frame_requested)
        return content_w, content_h, frame_w, 0
    if not max_edge:
        frame_w = frame_width_for(src_w, src_h, None, frame_requested)
        return src_w, src_h, frame_w, margin_requested
    long_edge = int(max_edge)
    frame_w = min(frame_width_for(src_w, src_h, long_edge, frame_requested), (long_edge - 1) // 2)
    margin_w = min(margin_requested, long_edge - 1)
    while True:
        if src_w >= src_h:
            placed = _place_width(src_w, src_h, long_edge, frame_w, margin_w) \
                or _place_height(src_w, src_h, long_edge, frame_w, margin_w)
        else:
            placed = _place_height(src_w, src_h, long_edge, frame_w, margin_w) \
                or _place_width(src_w, src_h, long_edge, frame_w, margin_w)
        if placed:
            photo_w, photo_h = placed
            if frame_w > 0 and 2 * frame_w > min(photo_w, photo_h):
                frame_w -= 1
                continue
            return photo_w, photo_h, frame_w, margin_w
        if margin_w > 0:
            margin_w -= 1
            continue
        if frame_w > 0:
            frame_w -= 1
            continue
        content_w, content_h, _ = framed_content_size(src_w, src_h, long_edge, 0)
        return content_w, content_h, 0, 0


def framed_content_size(
    src_w: int, src_h: int, max_edge: int | None, requested: int,
) -> tuple[int, int, int]:
    """枠を足す前の写真サイズと、実際に使う枠幅。余白は含まない。

    戻り値は (content_w, content_h, frame_w)。frame_w > 0 かつ max_edge
    があるとき、ファイルの長辺は content の長辺 + 2*frame_w = max_edge。
    """
    f = frame_width_for(src_w, src_h, max_edge, requested)
    if src_w <= 0 or src_h <= 0:
        return 0, 0, 0
    long = max(src_w, src_h)
    if f > 0 and max_edge:
        scale = (int(max_edge) - 2 * f) / long
        return max(1, round(src_w * scale)), max(1, round(src_h * scale)), f
    if max_edge and long != max_edge:
        scale = int(max_edge) / long
        return max(1, round(src_w * scale)), max(1, round(src_h * scale)), 0
    return src_w, src_h, f


def _frame_rgb(color: str) -> tuple[int, int, int]:
    n = int(color[1:], 16)
    return (n >> 16) & 255, (n >> 8) & 255, n & 255


def _resize_long_edge(img: Image.Image, max_edge: int) -> Image.Image:
    """長辺を max_edge px に合わせる (不足なら拡大、超過なら縮小)。LANCZOS。"""
    w, h = img.size
    long = max(w, h)
    if long <= 0 or long == max_edge:
        return img
    scale = max_edge / long
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    if (nw, nh) == (w, h):
        return img
    return img.resize((nw, nh), Image.LANCZOS)


def _encode_image(img: Image.Image, fmt: str, quality: int, save_exif) -> bytes:
    kwargs: dict = {}
    if fmt in ("jpeg", "webp"):
        kwargs["quality"] = int(quality)
    if save_exif:
        kwargs["exif"] = save_exif
    buf = io.BytesIO()
    img.save(buf, fmt.upper(), **kwargs)
    return buf.getvalue()


def _encode_to_target_bytes(
    img: Image.Image, fmt: str, target_bytes: int, save_exif,
) -> bytes:
    """JPEG/WebP の quality を二分探索し、target_bytes 以下で最も高画質な結果を返す。

    最低 quality=1 でも超える場合はその結果を返す (これ以上小さくできない)。
    """
    smallest = _encode_image(img, fmt, 1, save_exif)
    if len(smallest) > target_bytes:
        return smallest
    lo, hi = 1, 100
    best = smallest
    while lo <= hi:
        mid = (lo + hi) // 2
        data = _encode_image(img, fmt, mid, save_exif)
        if len(data) <= target_bytes:
            best = data
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def export_photo(
    src: Path,
    crop: dict | None = None,          # {x, y, w, h} 0-1 正規化
    watermark: dict | None = None,     # {text, position, opacity}
    strip_metadata: bool = True,       # True = EXIF 全除去 (GPS・シリアル等を確実に落とす)
    fmt: str = "jpeg",
    quality: int = 92,
    max_edge: int | None = 2048,
    target_bytes: int | None = None,   # JPEG/WebP のみ。このバイト数以下になるよう quality を調整
    frame: dict | None = None,         # {width, color}。幅 0 / None は枠なし
    margin: dict | None = None,        # {width, color}。写真の下、枠の内側。幅 0 / None はなし
    caption: list | None = None,       # [{text, weight}]。写真の下の帯に段組みで収める
    caption_place: str | None = None,  # "margin" か "frame"。描く矩形は幅で決める
    caption_font: str | None = None,   # gothic / mincho / mplus。上段だけ太字面
) -> tuple[bytes, str]:
    # with で開き、画素データを読み切ってから閉じる (開いたままだと大量書き出し時に
    # FD を消費し続ける。scanner.py の extract_one と同じ理由)。RAWはscanner.pyと
    # 同じく埋め込みプレビュー経由 (フル現像はしない) — 埋め込みJPEGなら自身の
    # EXIFを持つことがあるためexif_bytesも拾えるが、半解像度フォールバック時は
    # 情報が無いため空のままになる (他形式のEXIF欠如時と同じ扱い)
    ext = src.suffix.lower().lstrip(".")
    if raw_utils.is_raw(ext):
        img = raw_utils.load_raw_preview(src)
        exif_bytes = img.info.get("exif")
        img = img.convert("RGB")
    else:
        with Image.open(src) as im:
            exif_bytes = im.info.get("exif")
            img = ImageOps.exif_transpose(im).convert("RGB")
            img.load()

    if crop:
        w, h = img.size
        box = (round(crop["x"] * w), round(crop["y"] * h),
               round((crop["x"] + crop["w"]) * w), round((crop["y"] + crop["h"]) * h))
        box = (max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3]))
        if box[2] - box[0] >= 16 and box[3] - box[1] >= 16:
            img = img.crop(box)

    # 枠と下の余白は切り出しの後。長辺を指定しているときは、両方を含んだ
    # ファイルの長辺がその数字になるよう、先に中の写真だけを縮める（または拡げる）。
    # 透かしは写真に載せる。余白はその下、枠は一番外側。
    frame_requested = int(frame["width"]) if frame else 0
    margin_requested = int(margin["width"]) if margin else 0
    content_w, content_h, frame_w, margin_w = export_layout(
        img.width, img.height, max_edge, frame_requested, margin_requested)
    if content_w > 0 and content_h > 0 and (content_w, content_h) != img.size:
        img = img.resize((content_w, content_h), Image.LANCZOS)

    if watermark and (watermark.get("text") or watermark.get("image_data_url")):
        img = _draw_watermark(img, watermark)

    # 縁がファイルに残るときの余白は、縁と同じ色で塗る。
    if margin_w > 0 and frame_w > 0:
        margin = align_margin_color(frame, margin)
    if margin_w > 0:
        band = Image.new("RGB", (img.width, img.height + margin_w), _frame_rgb(margin["color"]))
        band.paste(img, (0, 0))
        img = band
    if frame_w > 0:
        img = ImageOps.expand(img, border=frame_w, fill=_frame_rgb(frame["color"]))
    # 撮影情報は大きさに影響しない。余白があるときは余白と下の枠を一つの帯にする。
    if caption and caption_place in ("margin", "frame"):
        img = _paint_caption(
            img, caption, frame_w, margin_w, frame, margin, caption_font)

    # EXIF: 既定は全除去 (GPS + シリアル等を確実に落とす)。
    # strip_metadata=False のときは元 EXIF をそのまま引き継ぐ (全部残る)
    save_exif = None
    if not strip_metadata and exif_bytes:
        save_exif = exif_bytes

    stem = re.sub(r"[^\w\-]", "_", src.stem)
    ext = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}[fmt]
    filename = f"{stem}_edit{ext}"

    if target_bytes and fmt in ("jpeg", "webp"):
        data = _encode_to_target_bytes(img, fmt, target_bytes, save_exif)
    else:
        data = _encode_image(img, fmt, quality, save_exif)
    return data, filename


def _load_watermark_image(data_url: str) -> Image.Image:
    """"data:image/...;base64,..." 形式の透かし画像をRGBAで読み込む。

    フロントはFileReaderでアルファチャンネル付きPNG/WebP等をそのままdata URL化して
    送ってくる (base64、JSON本文に載せる — multipartへの切り替えを避けるための選択)。
    """
    try:
        _, b64data = data_url.split(",", 1)
        raw = base64.b64decode(b64data)
    except (ValueError, base64.binascii.Error) as e:
        raise ValueError(f"invalid watermark image data: {e}") from e
    if len(raw) > WATERMARK_IMAGE_MAX_BYTES:
        raise ValueError(
            f"watermark image too large ({len(raw)} bytes, "
            f"max {WATERMARK_IMAGE_MAX_BYTES})")
    img = Image.open(io.BytesIO(raw))
    if img.width * img.height > WATERMARK_IMAGE_MAX_PIXELS:
        raise ValueError(f"watermark image resolution too large ({img.width}x{img.height})")
    img.load()
    return img.convert("RGBA")


def _draw_watermark(img: Image.Image, wm: dict) -> Image.Image:
    position = wm.get("position", "bottom-right")
    opacity = max(0.05, min(1.0, float(wm.get("opacity", 0.6))))
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    margin = max(10, img.height // 60)

    if wm.get("image_data_url"):
        wm_img = _load_watermark_image(wm["image_data_url"])
        # サイズは書き出し画像の幅に対する割合 (index.html の expWmImgSize と同じ指標
        # なのでプレビューとWYSIWYGになる)。アスペクト比は保持する
        size_pct = max(1.0, min(100.0, float(wm.get("image_size_pct", 20))))
        target_w = max(1, round(img.width * size_pct / 100))
        target_h = max(1, round(wm_img.height * target_w / wm_img.width))
        wm_img = wm_img.resize((target_w, target_h), Image.LANCZOS)
        if opacity < 1.0:  # 画像自体のアルファに、透過率スライダーをさらに掛け合わせる
            alpha = wm_img.split()[3].point(lambda a: round(a * opacity))
            wm_img.putalpha(alpha)
        tw, th = wm_img.size
        x = margin if "left" in position \
            else img.width - tw - margin if "right" in position \
            else (img.width - tw) / 2
        y = margin if "top" in position \
            else img.height - th - margin if "bottom" in position \
            else (img.height - th) / 2
        overlay.paste(wm_img, (round(x), round(y)), wm_img)
        return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    text = wm.get("text")
    if not text:
        return img
    draw = ImageDraw.Draw(overlay)
    # フォントサイズは書き出し画像の高さに対する割合 (index.html の expWmSize と
    # 同じ指標。既定2.5%は旧固定値 img.height//40 と一致させてある)
    size_pct = max(0.5, min(20.0, float(wm.get("size_pct", 2.5))))
    font = _load_font(max(14, round(img.height * size_pct / 100)), wm.get("font"))
    l, t, r, b = draw.textbbox((0, 0), text, font=font)
    tw, th = r - l, b - t

    # 横位置: left/right instruct 端寄せ、それ以外 (top/bottom 単独) は水平中央
    if "left" in position:
        x = margin
    elif "right" in position:
        x = img.width - tw - margin
    else:
        x = (img.width - tw) / 2
    # 縦位置: top/bottom は端寄せ、それ以外 (left/right 単独) は垂直中央
    if "top" in position:
        y = margin
    elif "bottom" in position:
        y = img.height - th - margin - t
    else:
        y = (img.height - th) / 2 - t

    alpha = round(255 * opacity)
    draw.text((x + 1, y + 1), text, font=font, fill=(0, 0, 0, alpha // 2))  # 影
    draw.text((x, y), text, font=font, fill=(255, 255, 255, alpha))
    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
