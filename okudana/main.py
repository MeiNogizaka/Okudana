"""Okudana API サーバ (M2)。

起動:
    python -m uvicorn okudana.main:app --port 8686

検索: SigLIP ベクトル検索 + キーワード検索 (ファイル名/タグ) の RRF 融合。
画像検索: SigLIP 類似 + pHash 再ランクで原本特定 (docs/design.md §3)。
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import backup as backup_mod
from . import export_regions, fts, ml, scanner
from . import __version__
from .db import open_db
from .palette import colors_from_json
from .paths import data_dir, env
from .vectors import VectorStore

log = logging.getLogger("okudana.main")
DATA_DIR = data_dir()
STATIC_DIR = Path(__file__).parent / "static"
RRF_K = 60
# Dockerfile が既定でENV設定する。コンテナにはデスクトップが無くファイル
# マネージャを開けないため、reveal系エンドポイント/UIボタンをここで判定して
# 出し分ける (GET /api/index/status の in_docker フィールド経由でフロントに伝える)
IN_DOCKER = env("DOCKER") == "1"
# フルバックアップzipのアップロード上限 (既定 32GiB)。大きいサムネライブラリ向け。
# 0 以下で無制限。環境変数 OKUDANA_BACKUP_MAX_UPLOAD_BYTES
# （未設定なら旧 PHOTOFINDER_BACKUP_MAX_UPLOAD_BYTES）で上書き可
_BACKUP_MAX_UPLOAD = int(env(
    "BACKUP_MAX_UPLOAD_BYTES", str(32 * 1024 ** 3)))
# ライブラリに入っていない画像の書き出し。索引にも data/ にも残さない。
# 受け取りは一時ファイルで、書き出し完了かダイアログを閉じたとき、または
# 放置されて TTL を過ぎたときに消す。
_EXT_MAX_BYTES = 256 * 1024 * 1024
_EXT_TTL_SEC = 30 * 60
_EXT_LOCK = threading.Lock()
_EXT: dict[str, dict] = {}

# 中断された復元があれば open_db より前に退避を書き戻す (空DB新規作成を防ぐ)。
# そのあとで旧ファイル名 photofinder.db を okudana.db へ改名する。
# 順番を逆にすると、旧名のまま成功した復元を「DBが無い」と誤って巻き戻す。
_recovered = backup_mod.recover_incomplete_restore(DATA_DIR)
if _recovered:
    log.warning("startup recovery: %s", _recovered)
backup_mod.adopt_legacy_database(DATA_DIR)
_legacy_n = backup_mod.cleanup_legacy_db_snapshots(DATA_DIR)
if _legacy_n:
    log.info("removed %d legacy weekly DB snapshot(s) under backup/", _legacy_n)

app = FastAPI(
    title="Okudana", version=__version__,
    license_info={"name": "AGPL-3.0", "url": "https://www.gnu.org/licenses/agpl-3.0.html"},
)
db = open_db(DATA_DIR)
vstore = VectorStore(DATA_DIR)
# db (LockedConnection) の内部ロックを共有する。個々の db.execute() は
# それ自体で直列化されるが、複数の execute() にまたがる書き込みシーケンスを
# 他スレッドの読み書きに割り込まれず一括りにするため、この with ブロックで
# 明示的に囲む (RLock なので内側の execute() が再入してもデッドロックしない)
_db_write = db.lock


def _reveal_in_file_manager(path: Path) -> None:
    """OS のファイルマネージャでファイルの場所を開く。

    Dockerコンテナにはデスクトップが無いため呼び出し前にIN_DOCKERで弾く
    (呼び出し元のエンドポイント参照)。bareメタル/venv でのローカル開発実行
    (macOS/Linuxデスクトップ) のみを対象とする — 旧app2/photofinderにあった
    Windows Explorer向けWin32シェルAPI実装は、配布がDocker専用になり
    Windows自体が対象プラットフォームで無くなったため削除した。
    """
    import sys
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])


# ================================================================ search ====

def _like_escape(s: str) -> str:
    """LIKE パターン用エスケープ。ユーザ入力の % _ をリテラル扱いにする。"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_filters(date_from, date_to, camera, ext, tags,
                   place=None, bbox=None, posted=None, exported=None) -> tuple[list, list]:
    conds, args = ["p.deleted=0", "p.index_state='complete'"], []
    if posted is not None:
        conds.append(
            ("EXISTS" if posted else "NOT EXISTS")
            + " (SELECT 1 FROM photo_posts pp WHERE pp.photo_id=p.id)")
    if exported is not None:
        conds.append("p.exported_at IS " + ("NOT NULL" if exported else "NULL"))
    if date_from:
        conds.append("p.taken_at >= ?"); args.append(date_from)
    if date_to:
        conds.append("p.taken_at <= ?"); args.append(date_to + "T23:59:59")
    if camera:
        cams = camera.split(",")
        conds.append(f"e.camera_model IN ({','.join('?' * len(cams))})")
        args += cams
    if ext:
        exts = [x.lower().lstrip(".") for x in ext.split(",")]
        conds.append(f"p.ext IN ({','.join('?' * len(exts))})")
        args += exts
    if place:
        pat = f"%{_like_escape(place)}%"
        conds.append(
            "EXISTS (SELECT 1 FROM geo g WHERE g.photo_id=p.id AND ("
            "g.prefecture LIKE ? ESCAPE '\\' OR g.city LIKE ? ESCAPE '\\' "
            "OR g.poi_name LIKE ? ESCAPE '\\' OR g.poi_alt LIKE ? ESCAPE '\\'))")
        args += [pat, pat, pat, pat]
    if bbox:  # minLon,minLat,maxLon,maxLat (api-spec 準拠)
        west, south, east, north = bbox
        conds.append(
            "p.id IN (SELECT photo_id FROM photo_rtree "
            "WHERE min_lat>=? AND max_lat<=? AND min_lon>=? AND max_lon<=?)")
        args += [south, north, west, east]
    for tag in (tags.split(",") if tags else []):
        conds.append(
            "EXISTS (SELECT 1 FROM photo_tags pt JOIN tags t ON t.id=pt.tag_id "
            "WHERE pt.photo_id=p.id AND t.name=? AND pt.verified>=0)")
        args.append(tag)
    return conds, args


def _keyword_ranks(q: str, limit: int = 200) -> list[int]:
    """FTS5 (BM25, 分かち書き) を主とし、ファイル名 LIKE を補完として融合。"""
    fts_ids = fts.fts_ranks(db, q, limit)
    rows = db.execute(
        """SELECT p.id FROM photos p
           WHERE p.deleted=0 AND p.index_state='complete'
             AND p.path LIKE ? ESCAPE '\\'
           ORDER BY p.taken_at DESC LIMIT ?""",
        (f"%{_like_escape(q)}%", limit),
    ).fetchall()
    like_ids = [r["id"] for r in rows]
    if not like_ids:
        return fts_ids
    if not fts_ids:
        return like_ids
    return _rrf_fuse(fts_ids, like_ids)


def _rrf_fuse(*rankings: list[int]) -> list[int]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, pid in enumerate(ranking):
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (RRF_K + rank + 1)
    return sorted(scores, key=lambda i: scores[i], reverse=True)


def _filter_ids(ids: list[int], conds: list, args: list) -> list[int]:
    """候補 id 群に SQL フィルタを適用し、入力順 (=スコア順) を保って返す。"""
    if not ids:
        return []
    ok: set[int] = set()
    for chunk_at in range(0, len(ids), 500):  # SQLite 変数上限対策
        chunk = ids[chunk_at:chunk_at + 500]
        where = " AND ".join(conds + [f"p.id IN ({','.join('?' * len(chunk))})"])
        ok.update(r["id"] for r in db.execute(
            f"SELECT p.id FROM photos p LEFT JOIN exif e ON e.photo_id=p.id "
            f"WHERE {where}", args + chunk))
    return [i for i in ids if i in ok]


def _hydrate(ids: list[int]) -> list[dict]:
    if not ids:
        return []
    rows = db.execute(
        f"""SELECT p.id, p.path, p.taken_at, p.width, p.height, p.ext, p.xxhash,
                   p.exported_at,
                   (SELECT group_concat(t.name, ',') FROM (
                       SELECT t.name FROM photo_tags pt JOIN tags t ON t.id=pt.tag_id
                       WHERE pt.photo_id=p.id AND pt.verified>=0
                       ORDER BY pt.conf DESC LIMIT 3) t) AS top_tags,
                   (SELECT 1 FROM photo_posts pp WHERE pp.photo_id=p.id LIMIT 1) AS has_post
            FROM photos p WHERE p.id IN ({','.join('?' * len(ids))})""",
        ids,
    ).fetchall()
    by_id = {r["id"]: r for r in rows}
    return [
        {
            "id": i,
            # xxhash をクエリに含めて内容アドレス化する。photo_id は固定でも
            # 中身は再抽出で変わりうる (同一パスへの上書き等) ため、
            # id だけをキーにした URL に長期 immutable キャッシュを付けると
            # 内容が変わった後も古い画像がブラウザに残り続けてしまう
            "thumb_url": f"/api/photos/{i}/thumb?h={by_id[i]['xxhash']}",
            "taken_at": by_id[i]["taken_at"],
            "width": by_id[i]["width"], "height": by_id[i]["height"],
            "ext": by_id[i]["ext"],
            "filename": Path(by_id[i]["path"]).name,
            "top_tags": (by_id[i]["top_tags"] or "").split(",")
                        if by_id[i]["top_tags"] else [],
            "posted": bool(by_id[i]["has_post"]),
            "exported": by_id[i]["exported_at"] is not None,
        }
        for i in ids if i in by_id
    ]


def _widen_k(conds: list, args: list) -> int:
    """FAISS検索のtop-kをフィルタの絞り込み強度に応じて200〜2000へ動的に広げる。

    以前はk=200固定で、docs/design.mdが意図していた「フィルタが狭いほど
    広いkを使う」という設計は未実装のまま乖離していた。フィルタ後の残存率
    (selectivity) が低いほど、FAISSの上位200件がフィルタでほぼ全滅して
    hitが極端に減る事態を避けるため広いkを使う。_build_filtersの結果
    (conds, args) をそのまま使い、空クエリbrowseパスと同じ軽量COUNTパターンを
    再利用する (新規クエリを1本追加するだけ)。
    """
    total = db.execute(
        "SELECT count(*) AS c FROM photos WHERE deleted=0 AND index_state='complete'"
    ).fetchone()["c"]
    if total == 0:
        return 200
    where = " AND ".join(conds)
    filtered = db.execute(
        f"SELECT count(*) AS c FROM photos p LEFT JOIN exif e ON e.photo_id=p.id "
        f"WHERE {where}", args).fetchone()["c"]
    selectivity = filtered / total
    if selectivity >= 0.5:
        k = 200
    elif selectivity >= 0.1:
        k = 500
    elif selectivity >= 0.02:
        k = 1000
    else:
        k = 2000
    return min(k, total)


@app.get("/api/search")
def search(
    q: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    camera: str | None = None,
    ext: str | None = None,
    tags: str | None = None,
    place: str | None = None,
    bbox: str | None = None,  # minLon,minLat,maxLon,maxLat
    posted: bool | None = None,  # X投稿リンクの有無で絞り込み (未指定なら全件)
    exported: bool | None = None,  # 書き出し済みか否かで絞り込み (未指定なら全件)
    mode: str = Query("hybrid", pattern="^(hybrid|text|vector)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),  # ブラウズ時の時系列順
    limit: int = Query(100, le=500),
    offset: int = 0,
):
    bbox_vals = None
    if bbox:
        try:
            bbox_vals = [float(v) for v in bbox.split(",")]
            assert len(bbox_vals) == 4
        except (ValueError, AssertionError):
            raise HTTPException(422, "bbox must be minLon,minLat,maxLon,maxLat")
    conds, args = _build_filters(date_from, date_to, camera, ext, tags,
                                 place=place, bbox=bbox_vals, posted=posted, exported=exported)

    if not q:  # ブラウズ: 時系列 (order=desc 新しい順 / asc 古い順)
        where = " AND ".join(conds)
        direction = "ASC" if order == "asc" else "DESC"
        # 書き出し済み絞り込み時は書き出し日時順 (最近書き出した順がデフォルト)。
        # 未書き出し/未指定は exported_at が NULL のままなので従来通り撮影日時順。
        sort_col = "p.exported_at" if exported else "p.taken_at"
        total = db.execute(
            f"SELECT count(*) AS c FROM photos p LEFT JOIN exif e ON e.photo_id=p.id "
            f"WHERE {where}", args).fetchone()["c"]
        rows = db.execute(
            f"SELECT p.id FROM photos p LEFT JOIN exif e ON e.photo_id=p.id "
            f"WHERE {where} ORDER BY {sort_col} {direction} LIMIT ? OFFSET ?",
            args + [limit, offset]).fetchall()
        items = _hydrate([r["id"] for r in rows])
        return {"items": items, "total_estimate": total,
                "next_cursor": str(offset + limit) if total > offset + limit else None,
                "suggested_filters": []}

    use_vec = mode in ("hybrid", "vector") and ml.runtime.available and vstore.count > 0
    vec_k = _widen_k(conds, args) if use_vec else 200
    vec_ids = [i for i, _ in vstore.search(ml.runtime.siglip_text(q), k=vec_k)] if use_vec else []
    kw_ids = _keyword_ranks(q) if mode in ("hybrid", "text") else []

    if mode == "vector":
        fused = vec_ids
    elif mode == "text" or not use_vec:
        fused = kw_ids
    else:
        fused = _rrf_fuse(kw_ids, vec_ids)

    filtered = _filter_ids(fused, conds, args)
    page = filtered[offset:offset + limit]
    return {
        "items": _hydrate(page),
        "total_estimate": len(filtered),
        "next_cursor": str(offset + limit) if len(filtered) > offset + limit else None,
        "suggested_filters": [],  # M4: クエリ解析で日付/地名候補を返す
    }


@app.post("/api/search/by-image")
async def search_by_image(image: UploadFile = File(...), limit: int = 30):
    """画像類似検索 + pHash 再ランクで原本特定 (docs/design.md §3.2)。"""
    if not ml.runtime.available:
        raise HTTPException(503, "ML models not installed (models/siglip)")
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(await image.read()))
    except Exception:
        raise HTTPException(422, "cannot decode image")
    img = ImageOps.exif_transpose(img).convert("RGB")

    cands = vstore.search(ml.runtime.siglip_image(img), k=50)
    ph = ml.phash64(img)

    exact, similar = [], []
    for pid, score in cands:
        row = db.execute(
            "SELECT phash FROM photos WHERE id=? AND deleted=0", (pid,)).fetchone()
        if row is None:
            continue  # tombstone
        ham = ml.hamming(ph, row["phash"]) if row["phash"] else 64
        (exact if ham <= 10 else similar).append((pid, score, ham))

    exact.sort(key=lambda t: t[2])  # 同一候補はハミング距離の近い順
    exact_items = _hydrate([p for p, _, _ in exact])
    for it, (_, score, ham) in zip(exact_items, exact):
        it["score"], it["hamming"] = round(score, 4), ham
        it["path"] = photo_detail(it["id"])["path"]
    sim_items = _hydrate([p for p, _, _ in similar[:limit]])
    for it, (_, score, _) in zip(sim_items, similar):
        it["score"] = round(score, 4)
    return {"exact": exact_items, "similar": sim_items}


# ================================================================ photos ====

def _photo_or_404(photo_id: int):
    row = db.execute(
        """SELECT p.*, r.path AS root_path FROM photos p
           JOIN roots r ON r.id=p.root_id WHERE p.id=? AND p.deleted=0""",
        (photo_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "photo not found")
    return row


@app.get("/api/photos/{photo_id}")
def photo_detail(photo_id: int):
    p = _photo_or_404(photo_id)
    e = db.execute("SELECT * FROM exif WHERE photo_id=?", (photo_id,)).fetchone()
    tags = db.execute(
        """SELECT t.id, t.name, t.kind, pt.conf, pt.source, pt.verified
           FROM photo_tags pt JOIN tags t ON t.id=pt.tag_id
           WHERE pt.photo_id=? ORDER BY pt.verified DESC, pt.conf DESC""",
        (photo_id,),
    ).fetchall()
    detections = db.execute(
        """SELECT d.label, d.conf, d.bbox,
                  b.species_ja, b.species_sci, b.conf AS bird_conf,
                  b.topk_json, b.confirmed
           FROM detections d LEFT JOIN bird_ids b ON b.detection_id = d.id
           WHERE d.photo_id=? ORDER BY d.conf DESC""",
        (photo_id,),
    ).fetchall()
    geo_row = db.execute("SELECT * FROM geo WHERE photo_id=?", (photo_id,)).fetchone()
    ocr_rows = db.execute(
        "SELECT text, conf FROM ocr_texts WHERE photo_id=? ORDER BY conf DESC",
        (photo_id,),
    ).fetchall()
    post_rows = db.execute(
        """SELECT id, url, posted_at, caption_snippet, source, platform, platform_label,
                  note, created_at
           FROM photo_posts WHERE photo_id=? ORDER BY created_at DESC""",
        (photo_id,),
    ).fetchall()
    palette_row = db.execute(
        "SELECT colors_json FROM photo_palette WHERE photo_id=?", (photo_id,)
    ).fetchone()
    exif = {}
    if e:
        exif = {
            "camera_make": e["camera_make"], "camera_model": e["camera_model"],
            "lens_model": e["lens_model"], "focal_length_mm": e["focal_length_mm"],
            "f_number": e["f_number"], "shutter_speed": e["shutter_speed"],
            "iso": e["iso"],
        }
        if e["gps_lat"] is not None:
            exif["gps"] = {"lat": e["gps_lat"], "lon": e["gps_lon"],
                           "direction": e["gps_img_direction"]}
    return {
        "id": p["id"],
        "path": str(Path(p["root_path"]) / p["path"]),
        "taken_at": p["taken_at"], "size": p["size"],
        "width": p["width"], "height": p["height"], "ext": p["ext"],
        "xxhash": p["xxhash"],
        "exif": exif,
        "geo": {
            "country": geo_row["country"], "prefecture": geo_row["prefecture"],
            "city": geo_row["city"], "poi_name": geo_row["poi_name"],
            "poi_source": geo_row["poi_source"],
        } if geo_row else None,
        "detections": [
            {"label": d["label"], "conf": d["conf"],
             "bbox": [float(v) for v in d["bbox"].split(",")],
             **({"bird": {
                 "species_ja": d["species_ja"] or None,
                 "species_sci": d["species_sci"],
                 "conf": d["bird_conf"],
                 "confirmed": bool(d["confirmed"]),
                 "topk": json.loads(d["topk_json"]) if d["topk_json"] else [],
             }} if d["species_sci"] else {})}
            for d in detections
        ],
        "ocr": [{"text": o["text"], "conf": o["conf"]} for o in ocr_rows],
        "tags": [dict(t) for t in tags],
        "posts": [dict(r) for r in post_rows],
        "palette": colors_from_json(palette_row["colors_json"]) if palette_row else None,
    }


@app.get("/api/photos/{photo_id}/thumb")
def thumb(photo_id: int):
    p = _photo_or_404(photo_id)
    path = DATA_DIR / "thumbs" / p["xxhash"][:2] / f"{p['xxhash']}.webp"
    if not path.exists():
        raise HTTPException(404, "thumbnail not generated")
    return FileResponse(path, media_type="image/webp", headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "ETag": p["xxhash"],
    })


@app.get("/api/photos/{photo_id}/preview")
def preview(photo_id: int):
    path = scanner.get_or_make_preview(db, photo_id, DATA_DIR)
    if not path:
        raise HTTPException(404, "source file missing")
    # URL に ?h=xxhash が付き内容アドレス化されている (フロント側) ため、
    # thumb と同様に長期 immutable キャッシュにしても内容変更後に古い画像が
    # 残り続ける心配がない
    return FileResponse(path, media_type="image/webp", headers={
        "Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/api/photos/{photo_id}/file")
def original(photo_id: int):
    p = _photo_or_404(photo_id)
    src = Path(p["root_path"]) / p["path"]
    if not src.exists():
        raise HTTPException(404, "source file missing")
    return FileResponse(src, filename=src.name)


@app.post("/api/photos/{photo_id}/open-in-explorer")
def open_in_explorer(photo_id: int):
    if IN_DOCKER:
        raise HTTPException(501, "reveal is unavailable when running in Docker")
    p = _photo_or_404(photo_id)
    src = Path(p["root_path"]) / p["path"]
    if not src.exists():
        raise HTTPException(404, "source file missing")
    _reveal_in_file_manager(src)
    return {"ok": True}


@app.get("/api/export/options")
def export_options():
    """書き出しダイアログのフォント選択肢 (id/label) を返す。export.FONTS が唯一の定義元。"""
    from .export import DEFAULT_FONT, FONTS
    return {
        "fonts": [{"id": k, "label": v["label"]} for k, v in FONTS.items()],
        "default_font": DEFAULT_FONT,
    }


def _library_export_facts(photo) -> dict:
    """ライブラリ写真の撮影情報。日付は DB を優先し、編集ソフトはファイルから読む。"""
    from .exif_utils import extract_exif
    from .export import format_export_facts
    e = db.execute("SELECT * FROM exif WHERE photo_id=?", (photo["id"],)).fetchone()
    src = Path(photo["root_path"]) / photo["path"]
    file_exif = {}
    if src.exists():
        try:
            file_exif = extract_exif(src)
        except Exception:
            file_exif = {}
    raw = {
        "taken_at": photo["taken_at"] or file_exif.get("taken_at"),
        "make": (e["camera_make"] if e else None) or file_exif.get("make"),
        "model": (e["camera_model"] if e else None) or file_exif.get("model"),
        "lens": (e["lens_model"] if e else None) or file_exif.get("lens"),
        "focal": (e["focal_length_mm"] if e else None) or file_exif.get("focal"),
        "f": (e["f_number"] if e else None) or file_exif.get("f"),
        "ss": (e["shutter_speed"] if e else None) or file_exif.get("ss"),
        "iso": (e["iso"] if e else None) or file_exif.get("iso"),
        "software": file_exif.get("software"),
    }
    return format_export_facts(raw)


@app.get("/api/photos/{photo_id}/export-facts")
def export_facts(photo_id: int):
    """書き出し画面用の撮影情報。項目ごとの表示文字列。無い項目は含めない。"""
    return _library_export_facts(_photo_or_404(photo_id))


def _parse_export_request(body: dict) -> dict:
    """写真書き出しと、ライブラリ外の書き出しで共通のパラメータ検証。"""
    from .export import (
        MAX_EDGE_LIMIT, ExportRequestError, align_margin_color, parse_frame,
        parse_info, parse_margin,
    )
    fmt = body.get("format", "jpeg")
    if fmt not in ("jpeg", "png", "webp"):
        raise HTTPException(422, "format must be jpeg|png|webp")
    try:
        quality = int(body.get("quality", 92))
    except (TypeError, ValueError):
        raise HTTPException(422, "quality must be an integer")
    if not (1 <= quality <= 100):
        raise HTTPException(422, "quality must be 1..100")
    max_edge = None
    if body.get("max_edge"):
        try:
            max_edge = int(body["max_edge"])
        except (TypeError, ValueError):
            raise HTTPException(422, "max_edge must be an integer")
        if not (1 <= max_edge <= MAX_EDGE_LIMIT):
            raise HTTPException(422, f"max_edge must be 1..{MAX_EDGE_LIMIT}")
    target_bytes = None
    raw_mib = body.get("target_mib")
    if raw_mib not in (None, "", 0, 0.0):
        if fmt == "png":
            raise HTTPException(422, "target_mib is only valid for jpeg|webp")
        try:
            target_mib = float(raw_mib)
        except (TypeError, ValueError):
            raise HTTPException(422, "target_mib must be a number")
        if not (0 < target_mib <= 100):
            raise HTTPException(422, "target_mib must be in (0, 100]")
        target_bytes = int(target_mib * 1024 * 1024)  # 1 MiB = 1048576 バイト
    try:
        frame = parse_frame(body.get("frame"))
        margin = align_margin_color(frame, parse_margin(body.get("margin")))
        info = parse_info(body.get("info"))
    except ExportRequestError as ex:
        raise HTTPException(422, str(ex))
    return {
        "crop": body.get("crop"),
        "watermark": body.get("watermark"),
        "strip_metadata": body.get(
            "strip_metadata", body.get("strip_gps", True)),  # 旧名も受理
        "fmt": fmt,
        "quality": quality,
        "max_edge": max_edge,
        "target_bytes": target_bytes,
        "frame": frame,
        "margin": margin,
        "info": info,
    }


def _export_response(data: bytes, filename: str, fmt: str) -> Response:
    media_type = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[fmt]
    return Response(
        content=data, media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/photos/{photo_id}/export")
def export(photo_id: int, body: dict = Body(default={})):
    """切り出し + 縁 + 下余白 + 撮影情報 + 透かし + GPS除去で書き出し、ブラウザへ直接ダウンロード返却する。

    原本は変更しない。書き出し結果はコンテナ内に保存せず、レスポンスとして
    その場で返すのみ (以前は data/exports/ 配下に永続化していたが、Docker配布
    ではダウンロード後にコンテナ内へファイルを残しておく理由が無いため撤廃)。
    """
    from .export import caption_from_info, export_photo
    p = _photo_or_404(photo_id)
    src = Path(p["root_path"]) / p["path"]
    if not src.exists():
        raise HTTPException(404, "source file missing")
    opts = _parse_export_request(body)
    info = opts.pop("info")
    caption = caption_from_info(_library_export_facts(p), info)
    try:
        data, filename = export_photo(
            src, caption=caption,
            caption_place=info["place"] if info and caption else None,
            caption_font=(info or {}).get("font"), **opts)
    except Exception as ex:
        raise HTTPException(500, f"export failed: {ex}")
    with _db_write:
        db.execute("UPDATE photos SET exported_at=datetime('now') WHERE id=?", (photo_id,))
        # 自動記録に失敗しても書き出し自体は返す。範囲の保存だけ見送る。
        try:
            region_action = _auto_record_on_export(
                p, opts.get("crop"), opts.get("frame"), opts.get("margin"), info)
        except Exception:
            log.exception("export region auto-record failed")
            db.rollback()
            db.execute("UPDATE photos SET exported_at=datetime('now') WHERE id=?", (photo_id,))
            region_action = "error"
        db.commit()
    resp = _export_response(data, filename, opts["fmt"])
    resp.headers["X-Okudana-Export-Region"] = region_action
    return resp


def _auto_record_on_export(photo, crop, frame=None, margin=None, info=None) -> str:
    """設定がオンのとき、全体以外の切り出しを最新3件として残す。commit はしない。"""
    if get_setting("export_region_auto", "1") != "1":
        return "off"
    src_w, src_h = photo["width"], photo["height"]
    if not src_w or not src_h:
        return "nosize"
    if not isinstance(crop, dict):
        return "full"
    try:
        body = {
            "x": crop.get("x", 0), "y": crop.get("y", 0),
            "w": crop.get("w", 0), "h": crop.get("h", 0),
            "src_w": src_w, "src_h": src_h, "memo": "",
        }
        if frame:
            body["frame"] = frame
        if margin:
            body["margin"] = margin
        if info:
            body["info"] = info
        region = _parse_export_region(body)
    except HTTPException:
        return "skip"
    if region["w"] > 0.999 and region["h"] > 0.999:
        return "full"
    return export_regions.apply_auto_record(db, photo["id"], region)


def _parse_export_region(body: dict) -> dict:
    """写真ごとの切り出し1枠。割合は作業画像に対する 0-1。"""
    try:
        x = float(body["x"]); y = float(body["y"])
        w = float(body["w"]); h = float(body["h"])
        src_w = int(body["src_w"]); src_h = int(body["src_h"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "x, y, w, h, src_w, src_h are required")
    if not (0 < src_w <= 100_000 and 0 < src_h <= 100_000):
        raise HTTPException(422, "invalid source size")
    eps = 1e-3
    if not (w > 0 and h > 0 and x >= -eps and y >= -eps
            and x + w <= 1 + eps and y + h <= 1 + eps):
        raise HTTPException(422, "crop is out of range")
    x, y = max(0.0, x), max(0.0, y)
    w, h = min(w, 1 - x), min(h, 1 - y)
    if w <= 0 or h <= 0:
        raise HTTPException(422, "crop is out of range")
    from .export import (
        ExportRequestError, align_margin_color, parse_frame, parse_info, parse_margin,
    )
    try:
        frame = parse_frame(body.get("frame"))
        margin = align_margin_color(frame, parse_margin(body.get("margin")))
        info = parse_info(body.get("info"))
    except ExportRequestError as ex:
        raise HTTPException(422, str(ex))
    return {
        "x": x, "y": y, "w": w, "h": h, "src_w": src_w, "src_h": src_h,
        "memo": _clean_region_memo(body.get("memo")),
        "frame_width": frame["width"] if frame else 0,
        "frame_color": frame["color"] if frame else "",
        "margin_width": margin["width"] if margin else 0,
        "margin_color": margin["color"] if margin else "",
        "info_fields": ",".join(info["fields"]) if info else "",
        "info_place": info["place"] if info else "",
    }


def _clean_region_memo(value) -> str:
    memo = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(memo) > 200:
        raise HTTPException(422, "memo is too long")
    return memo


def _region_slot_or_422(slot: int) -> int:
    if slot not in (1, 2, 3):
        raise HTTPException(422, "slot must be 1, 2, or 3")
    return slot


@app.get("/api/photos/{photo_id}/export-regions")
def list_export_regions(photo_id: int):
    """この写真に記録した切り出し（最大3）。ブラウザの直前の枠とは別。"""
    _photo_or_404(photo_id)
    rows = db.execute(
        f"""SELECT {export_regions.REGION_COLUMNS}
            FROM photo_export_regions WHERE photo_id=? ORDER BY slot""",
        (photo_id,),
    ).fetchall()
    return [dict(r) for r in rows]


@app.put("/api/photos/{photo_id}/export-regions/{slot}")
def save_export_region(photo_id: int, slot: int, body: dict = Body(...)):
    """今の範囲とメモをその枠へ保存し、メモを検索索引へ入れる。"""
    _photo_or_404(photo_id)
    _region_slot_or_422(slot)
    region = _parse_export_region(body)
    with _db_write:
        if export_regions.region_is_locked(db, photo_id, slot):
            raise HTTPException(409, "ロック中です。外してから記録や削除ができます")
        db.execute(
            """INSERT INTO photo_export_regions
                 (photo_id, slot, x, y, w, h, src_w, src_h, memo,
                  frame_width, frame_color, margin_width, margin_color,
                  info_fields, info_place, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, datetime('now'))
               ON CONFLICT(photo_id, slot) DO UPDATE SET
                 x=excluded.x, y=excluded.y, w=excluded.w, h=excluded.h,
                 src_w=excluded.src_w, src_h=excluded.src_h,
                 memo=excluded.memo,
                 frame_width=excluded.frame_width, frame_color=excluded.frame_color,
                 margin_width=excluded.margin_width, margin_color=excluded.margin_color,
                 info_fields=excluded.info_fields, info_place=excluded.info_place,
                 updated_at=datetime('now')""",
            (photo_id, slot, region["x"], region["y"], region["w"], region["h"],
             region["src_w"], region["src_h"], region["memo"],
             region["frame_width"], region["frame_color"],
             region["margin_width"], region["margin_color"],
             region["info_fields"], region["info_place"]),
        )
        fts.update_fts(db, photo_id)
        db.commit()
        row = db.execute(
            f"""SELECT {export_regions.REGION_COLUMNS}
                FROM photo_export_regions WHERE photo_id=? AND slot=?""",
            (photo_id, slot),
        ).fetchone()
    return dict(row)


@app.patch("/api/photos/{photo_id}/export-regions/{slot}")
def patch_export_region(photo_id: int, slot: int, body: dict = Body(...)):
    """ロックの付け外し、またはメモだけの更新。枠の位置は変えない。"""
    _photo_or_404(photo_id)
    _region_slot_or_422(slot)
    if "locked" not in body and "memo" not in body:
        raise HTTPException(422, "locked or memo is required")
    memo = _clean_region_memo(body["memo"]) if "memo" in body else None
    locked = bool(body["locked"]) if "locked" in body else None
    with _db_write:
        row = None
        if memo is not None:
            row = export_regions.update_region_memo(db, photo_id, slot, memo)
        if locked is not None:
            row = export_regions.set_region_lock(db, photo_id, slot, locked)
        if row is None:
            raise HTTPException(404, "region not found")
        db.commit()
    return dict(row)


@app.delete("/api/photos/{photo_id}/export-regions/{slot}")
def delete_export_region(photo_id: int, slot: int):
    """その枠を消し、メモを検索索引から外す。ロック中は消さない。"""
    _photo_or_404(photo_id)
    _region_slot_or_422(slot)
    with _db_write:
        if export_regions.region_is_locked(db, photo_id, slot):
            raise HTTPException(409, "ロック中です。外してから記録や削除ができます")
        db.execute(
            "DELETE FROM photo_export_regions WHERE photo_id=? AND slot=?",
            (photo_id, slot),
        )
        fts.update_fts(db, photo_id)
        db.commit()
    return {"ok": True}


_EXT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def _ext_token_or_404(token: str) -> dict:
    if not _EXT_TOKEN_RE.match(token):
        raise HTTPException(404, "upload not found")
    with _EXT_LOCK:
        _ext_sweep()
        rec = _EXT.get(token)
    if rec is None or not rec["path"].exists():
        raise HTTPException(404, "upload not found")
    return rec


def _ext_sweep() -> None:
    """TTL を過ぎた一時ファイルを消す。呼び出し側が _EXT_LOCK を持っていること。"""
    now = time.time()
    dead = [k for k, v in _EXT.items() if now - v["created"] > _EXT_TTL_SEC]
    for key in dead:
        _ext_discard_locked(key)


def _ext_discard_locked(token: str) -> None:
    rec = _EXT.pop(token, None)
    if rec is None:
        return
    shutil.rmtree(rec["dir"], ignore_errors=True)


def _ext_stem(name: str) -> tuple[str, str]:
    """ダウンロード名に使う stem と、RAW 判定用の拡張子。パス区切りは捨てる。"""
    base = Path(name or "image").name
    stem = re.sub(r"[^\w\-]", "_", Path(base).stem)[:80] or "image"
    ext = Path(base).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        ext = ""
    return stem, ext


@app.post("/api/export/external")
async def stage_external_export(file: UploadFile = File(...)):
    """ライブラリ外の画像を一時的に受け取り、書き出し画面用のプレビューを作る。

    索引にも data/ にも残さない。トークンは 30 分で無効になる。
    """
    name = file.filename or "image"
    stem, ext = _ext_stem(name)
    tmp = Path(tempfile.mkdtemp(prefix="okudana-export-"))
    dest = tmp / f"{stem}{ext or '.img'}"
    size = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > _EXT_MAX_BYTES:
                    raise HTTPException(413, "file too large (max 256MiB)")
                out.write(chunk)
        if size <= 0:
            raise HTTPException(422, "empty file")
        img = scanner._open_working_image(dest)
        width, height = img.size
        img.thumbnail((scanner.PREVIEW_EDGE, scanner.PREVIEW_EDGE))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=85)
    except HTTPException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as ex:
        shutil.rmtree(tmp, ignore_errors=True)
        log.info("external export rejected %s: %s", name, ex)
        raise HTTPException(422, "cannot decode image")
    token = secrets.token_urlsafe(18)
    with _EXT_LOCK:
        _ext_sweep()
        _EXT[token] = {
            "dir": tmp,
            "path": dest,
            "name": f"{stem}{ext}",
            "width": width,
            "height": height,
            "preview": buf.getvalue(),
            "created": time.time(),
        }
    from .exif_utils import extract_exif
    from .export import format_export_facts
    try:
        facts = format_export_facts(extract_exif(dest))
    except Exception:
        facts = {}
    return {
        "token": token, "width": width, "height": height,
        "name": f"{stem}{ext or ''}", "facts": facts,
    }


@app.get("/api/export/external/{token}/preview")
def external_export_preview(token: str):
    rec = _ext_token_or_404(token)
    return Response(
        content=rec["preview"], media_type="image/webp",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/export/external/{token}")
def run_external_export(token: str, body: dict = Body(default={})):
    """一時ファイルを、ライブラリ内の写真と同じ手順で書き出して返す。

    photos.exported_at は更新しない。索引にも加えない。
    """
    from .exif_utils import extract_exif
    from .export import caption_from_info, export_photo, format_export_facts
    rec = _ext_token_or_404(token)
    opts = _parse_export_request(body)
    info = opts.pop("info")
    try:
        facts = format_export_facts(extract_exif(rec["path"]))
    except Exception:
        facts = {}
    caption = caption_from_info(facts, info)
    try:
        data, filename = export_photo(
            rec["path"], caption=caption,
            caption_place=info["place"] if info and caption else None,
            caption_font=(info or {}).get("font"), **opts)
    except Exception as ex:
        raise HTTPException(500, f"export failed: {ex}")
    return _export_response(data, filename, opts["fmt"])


@app.delete("/api/export/external/{token}")
def discard_external_export(token: str):
    if not _EXT_TOKEN_RE.match(token):
        return {"ok": True}
    with _EXT_LOCK:
        _ext_discard_locked(token)
    return {"ok": True}


# ================================================================== tags ====

@app.post("/api/photos/{photo_id}/tags")
def add_tag(photo_id: int, body: dict = Body(...)):
    _photo_or_404(photo_id)
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(422, "tag name required")
    with _db_write:
        db.execute("INSERT OR IGNORE INTO tags (name, kind) VALUES (?, 'manual')", (name,))
        tag_id = db.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()["id"]
        db.execute(
            "INSERT OR REPLACE INTO photo_tags (photo_id, tag_id, source, verified) "
            "VALUES (?,?, 'user', 1)", (photo_id, tag_id))
        fts.update_fts(db, photo_id)
        db.commit()
    return {"id": tag_id, "name": name, "kind": "manual", "source": "user",
            "conf": None, "verified": 1}


@app.delete("/api/photos/{photo_id}/tags/{tag_id}")
def remove_tag(photo_id: int, tag_id: int):
    with _db_write:
        db.execute("DELETE FROM photo_tags WHERE photo_id=? AND tag_id=?",
                   (photo_id, tag_id))
        fts.update_fts(db, photo_id)
        db.commit()
    return {"ok": True}


@app.patch("/api/photos/{photo_id}/tags/{tag_id}")
def verify_tag(photo_id: int, tag_id: int, body: dict = Body(...)):
    v = body.get("verified")
    if v not in (1, -1, 0):  # 0 = 確定/否認の取り消し（未確定に戻す）
        raise HTTPException(422, "verified must be 1, -1 or 0")
    with _db_write:
        db.execute("UPDATE photo_tags SET verified=? WHERE photo_id=? AND tag_id=?",
                   (v, photo_id, tag_id))
        fts.update_fts(db, photo_id)  # 否認タグは検索から除外される
        db.commit()
    return {"ok": True}


@app.get("/api/tags")
def suggest_tags(q: str = ""):
    rows = db.execute(
        "SELECT id, name FROM tags WHERE name LIKE ? ESCAPE '\\' ORDER BY name LIMIT 20",
        (f"%{_like_escape(q)}%",),
    ).fetchall()
    return [dict(r) for r in rows]


# ============================================================== x posts ====
# 過去にXへ投稿した写真とツイートURLを紐づけ、再投稿(重複投稿)を防ぐための機能。
# X側の画像は切り抜き・透かし等でファイルが完全一致しないことが多いため、
# 重複判定は xxhash/pHash の完全一致ではなく SigLIP 埋め込みの類似度で行う。

SIMILAR_POST_MIN_SCORE = 0.75  # 暫定値。実運用で誤検知/見逃しを見ながら調整する


def _fetch_oembed(url: str) -> dict:
    """X公式oEmbedでキャプション等をベストエフォート取得する。

    ネットワーク不通・非対応URL・レート制限等で失敗しても呼び出し元が
    気にせず続行できるよう、例外を投げず空 dict を返す。
    """
    import re
    import urllib.parse
    import urllib.request
    try:
        api_url = "https://publish.twitter.com/oembed?url=" + urllib.parse.quote(url, safe="")
        with urllib.request.urlopen(api_url, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}
    text = re.sub(r"<[^>]+>", " ", data.get("html", ""))
    text = re.sub(r"\s+", " ", text).strip()
    return {"caption_snippet": text[:200] or None}


def _similar_posted_photos(photo_id: int, limit: int = 5) -> list[dict]:
    """既に photo_posts を持つ写真の中から、対象写真とベクトル類似度が高いものを返す。

    切り抜き/透かし違いで完全一致しない「うっかり再投稿」を警告するための補助検索。
    ML未対応・未ベクトル化 (スキャン未完了等) の写真では空リストを返す
    (この機能自体が投稿リンクの登録をブロックすることはない)。
    """
    if not ml.runtime.available:
        return []
    vec = vstore.get_vector(photo_id)
    if vec is None:
        return []
    out = []
    for pid, score in vstore.search(vec, k=30):
        if pid == photo_id or score < SIMILAR_POST_MIN_SCORE:
            continue
        posts = db.execute(
            """SELECT pp.id, pp.url, pp.posted_at FROM photo_posts pp
               JOIN photos p ON p.id = pp.photo_id
               WHERE pp.photo_id=? AND p.deleted=0 ORDER BY pp.created_at""",
            (pid,)).fetchall()
        if not posts:
            continue
        item = _hydrate([pid])[0]
        item["score"] = round(score, 4)
        item["posts"] = [dict(r) for r in posts]
        out.append(item)
        if len(out) >= limit:
            break
    return out


@app.get("/api/photos/{photo_id}/posts/similar")
def similar_posted(photo_id: int):
    """この写真と類似度が高く、既にX投稿済みの写真を返す (重複投稿の警告用)。"""
    _photo_or_404(photo_id)
    return _similar_posted_photos(photo_id)


@app.post("/api/photos/{photo_id}/posts")
def add_post(photo_id: int, body: dict = Body(...)):
    _photo_or_404(photo_id)
    url = (body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(422, "url must be an absolute http(s) URL")
    platform = body.get("platform") or "x"
    if platform not in ("x", "instagram", "other"):
        raise HTTPException(422, "platform must be x, instagram, or other")
    platform_label = (body.get("platform_label") or "").strip() or None
    if platform != "other":
        platform_label = None
    posted_at = (body.get("posted_at") or "").strip() or None
    note = (body.get("note") or "").strip() or None
    # oEmbed は X のみ対応。他プラットフォームで呼んでも失敗するだけなので無駄な待ちを避ける
    meta = _fetch_oembed(url) if platform == "x" else {}
    with _db_write:
        cur = db.execute(
            "INSERT INTO photo_posts "
            "(photo_id, url, posted_at, caption_snippet, source, platform, platform_label, note) "
            "VALUES (?,?,?,?,'manual',?,?,?)",
            (photo_id, url, posted_at, meta.get("caption_snippet"),
             platform, platform_label, note))
        fts.update_fts(db, photo_id)
        db.commit()
    row = db.execute(
        "SELECT id, url, posted_at, caption_snippet, source, platform, platform_label, "
        "note, created_at "
        "FROM photo_posts WHERE id=?", (cur.lastrowid,)).fetchone()
    return {"post": dict(row), "duplicate_warnings": _similar_posted_photos(photo_id)}


@app.delete("/api/photos/{photo_id}/posts/{post_id}")
def remove_post(photo_id: int, post_id: int):
    with _db_write:
        db.execute("DELETE FROM photo_posts WHERE id=? AND photo_id=?", (post_id, photo_id))
        fts.update_fts(db, photo_id)
        db.commit()
    return {"ok": True}


# ======================================================== x archive import ==
# Xデータアーカイブ(zip)の一括取り込み (フェーズ2)。data/tweets.js の解析と
# SigLIP照合は archive_import.py に分離。ここでは HTTP 面 + photo_posts への
# 確定書き込みのみを扱う。候補一覧のレビュー確定は人間の判断を必須にする
# (自動で photo_posts へ書き込むと誤マッチのリンクが紛れ込みうるため)。

ARCHIVE_TMP_DIR = DATA_DIR / "tmp"
ARCHIVE_UPLOAD_CHUNK = 1 << 20  # 1MB


@app.post("/api/archive/import")
async def archive_import(
    file: UploadFile = File(...),
    date_from: str | None = Form(None),  # YYYY-MM-DD (投稿日で絞り込み、省略可)
    date_to: str | None = Form(None),
):
    from . import archive_import as ai
    # アップロード受付時点でロックを取る (try_acquire〜run_import完了まで
    # 一つのロックで直列化)。STATUS.running だけを見て後で書き込むと、2つの
    # 同時アップロードが両方このチェックを通過し、共有の一時ファイルを取り合う
    # 競合状態になりうるため
    if backup_mod.is_busy():
        return {"started": False, "reason": "backup or restore in progress"}
    if not ai.try_acquire():
        return {"started": False, "reason": "import already running"}
    # リクエストごとに一意な一時ファイル名にする (ロックで直列化した後も、
    # 前回の異常終了で残った同名ファイルとの衝突を避ける保険として)
    tmp_path = ARCHIVE_TMP_DIR / f"archive_import_{uuid.uuid4().hex}.zip"
    try:
        ARCHIVE_TMP_DIR.mkdir(parents=True, exist_ok=True)
        # zip をメモリに丸ごと読み込まず、チャンク単位でディスクへ流す
        # (Xアーカイブは動画込みで数GBになりうるため)
        with open(tmp_path, "wb") as f:
            while chunk := await file.read(ARCHIVE_UPLOAD_CHUNK):
                f.write(chunk)
        existing_urls = {r["url"] for r in db.execute("SELECT url FROM photo_posts")}

        def run():
            try:
                ai.run_import(tmp_path, vstore, existing_urls,
                              date_from=date_from or None, date_to=date_to or None)
            finally:
                tmp_path.unlink(missing_ok=True)
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        # スレッドが正常に起動した後は run_import() 側の finally が
        # ロック解放とtmpファイル削除を担う。ここに来るのはスレッド起動前
        # (zip書き込み中のI/Oエラー・DB読み取り失敗等) に限られるため、
        # このリクエスト自身でロックとtmpファイルの後始末をする
        ai.release()
        tmp_path.unlink(missing_ok=True)
        raise
    return {"started": True}


@app.get("/api/archive/import-status")
def archive_import_status():
    from . import archive_import as ai
    snap = ai.STATUS.snapshot()
    if snap["candidates"]:
        # thumb_url はここで内容アドレス化 (?h=xxhash) して付与する。
        # archive_import.py 側は main.py の _hydrate に依存させない (層を分ける)
        thumbs = {h["id"]: h["thumb_url"]
                  for h in _hydrate([c["photo_id"] for c in snap["candidates"]])}
        for c in snap["candidates"]:
            c["thumb_url"] = thumbs.get(c["photo_id"])
    return snap


ARCHIVE_SUGGEST_BUFFER_DAYS = 3  # 未確認のまま取りこぼした古い候補を拾えるよう余裕を持たせる


@app.get("/api/archive/suggested-date-from")
def archive_suggested_date_from():
    """次回のXアーカイブ取り込みで date_from に使う日付の目安を返す。

    Xのアーカイブ書き出しは常に全期間のエクスポートで、サーバ側に差分取得の
    手段がない。そのためアプリ側で「これまでにリンク済みの投稿のうち
    最新の投稿日」を記憶しておき、そこから数日分のバッファを引いた日付を
    目安として提示する (バッファがないと、レビュー未確定のまま残っていた
    境界付近の古い候補を次回取りこぼす恐れがあるため)。あくまで目安であり、
    確実に全件拾いたい場合は期間指定なしで取り込むこと。
    """
    row = db.execute(
        "SELECT MAX(posted_at) AS m FROM photo_posts WHERE posted_at IS NOT NULL"
    ).fetchone()
    if not row or not row["m"]:
        return {"date_from": None}
    try:
        latest = datetime.fromisoformat(row["m"])
    except ValueError:
        return {"date_from": None}  # posted_at がISO8601でない (パース失敗の生値) 場合は諦める
    suggested = (latest - timedelta(days=ARCHIVE_SUGGEST_BUFFER_DAYS)).date().isoformat()
    return {"date_from": suggested, "latest_linked_posted_at": row["m"]}


@app.post("/api/archive/import/confirm")
def archive_import_confirm(body: dict = Body(...)):
    """レビュー画面で確認した候補だけを photo_posts へ書き込む。

    body: {"accepted": [{"photo_id": int, "tweet_id": str}, ...]}
    """
    from . import archive_import as ai
    accepted = body.get("accepted") or []
    by_key = {(c.photo_id, c.tweet_id): c for c in ai.STATUS.candidates}
    # 同一ツイートの複数画像が同じローカル写真にマッチするケースがあり、
    # (photo_id, tweet_id) が重複するチェック項目が送られてくることがある。
    # 重複挿入 (同じ投稿を指す photo_posts 行が2本できる) を避けるため一意化する
    seen: set[tuple[int, str]] = set()
    written = 0
    with _db_write:
        for item in accepted:
            key = (item.get("photo_id"), str(item.get("tweet_id")))
            if key in seen:
                continue
            c = by_key.get(key)
            if not c:
                continue
            seen.add(key)
            db.execute(
                "INSERT INTO photo_posts (photo_id, url, posted_at, caption_snippet, source) "
                "VALUES (?,?,?,?,'archive')",
                (c.photo_id, c.url, c.posted_at, c.text[:200] or None))
            fts.update_fts(db, c.photo_id)
            written += 1
        db.commit()
    ai.STATUS.candidates = []  # 確定後は候補をクリアして二重登録・再表示を防ぐ
    ai.STATUS.phase = "idle"
    return {"written": written}


@app.post("/api/archive/import/dismiss")
def archive_import_dismiss():
    """レビュー結果を何も確定せず破棄する。"""
    from . import archive_import as ai
    ai.STATUS.candidates = []
    ai.STATUS.phase = "idle"
    return {"ok": True}


# ================================================================= roots ====

@app.get("/api/roots")
def list_roots():
    rows = db.execute("SELECT * FROM roots").fetchall()
    counts = {
        r["root_id"]: r["c"]
        for r in db.execute(
            "SELECT root_id, count(*) AS c FROM photos WHERE deleted=0 GROUP BY root_id")
    }
    return [dict(r) | {"photo_count": counts.get(r["id"], 0)} for r in rows]


@app.post("/api/roots")
def add_root(body: dict = Body(...)):
    path = (body.get("path") or "").strip()
    if not path or not Path(path).is_dir():
        raise HTTPException(422, f"folder not found: {path}")
    # 復元中に open_db が空DBを作る競合を避けるため、busy 中はフォルダ追加自体を拒否
    _reject_if_backup_busy()
    ext_filter = body.get("ext_filter", "jpg;jpeg;png;heic")
    recursive = 0 if body.get("recursive") is False else 1  # 既定は再帰
    with _db_write:
        cur = db.execute(
            "INSERT OR IGNORE INTO roots (path, ext_filter, recursive) VALUES (?,?,?)",
            (path, ext_filter, recursive))
        db.commit()
    if cur.rowcount == 0:
        raise HTTPException(409, "root already exists")
    # 追加フォルダを即インデックス。スキャン実行中なら完了を待って続けて実行する
    _start_scan_thread(cur.lastrowid, wait=True)
    return {"id": cur.lastrowid, "path": path, "ext_filter": ext_filter,
            "recursive": recursive}


@app.delete("/api/roots/{root_id}")
def delete_root(root_id: int):
    """フォルダをインデックスから除外する。写真ファイルには一切触れない。

    インデックス上のレコード (photos + 付随データ) は完全削除する。
    tombstone (deleted=1) では photos が roots を参照したままになり
    FK 制約で root 行を消せないため。ベクトルは削除直後にこの関数内で
    再構築して物理的に除去する (HNSW は remove 非対応で放置すると
    死んだ id が類似検索の上位k件に混入し精度が落ちるため)。
    """
    if not db.execute("SELECT 1 FROM roots WHERE id=?", (root_id,)).fetchone():
        raise HTTPException(404, "root not found")
    if scanner.STATUS.running:
        # スキャン中に消すと抽出スレッドと競合する (存在しない photo への書き込み等)
        raise HTTPException(409, "scan running - try again after it finishes")
    with _db_write:
        ids = [r["id"] for r in db.execute(
            "SELECT id FROM photos WHERE root_id=?", (root_id,))]
        for chunk_at in range(0, len(ids), 500):
            chunk = ids[chunk_at:chunk_at + 500]
            ph = ",".join("?" * len(chunk))
            # FK CASCADE の無い付随テーブルを先に掃除
            db.execute(f"DELETE FROM photos_fts WHERE rowid IN ({ph})", chunk)
            db.execute(f"DELETE FROM photo_rtree WHERE photo_id IN ({ph})", chunk)
            db.execute(f"DELETE FROM faiss_pending WHERE photo_id IN ({ph})", chunk)
        # exif/geo/detections/bird_ids/ocr_texts/photo_tags は ON DELETE CASCADE
        db.execute("DELETE FROM photos WHERE root_id=?", (root_id,))
        db.execute("DELETE FROM roots WHERE id=?", (root_id,))
        db.commit()
    _rebuild_vectors()
    return {"ok": True, "removed_photos": len(ids)}


# ================================================================ settings ==

# 真偽値として扱う設定キーの一覧 (PATCH で受け付けるキーもここで制限)
BOOL_SETTINGS = {"scan_on_startup", "palette_note", "export_region_auto"}
# 列挙値。palette_layout はレビュー画面のカラーパレット配置
ENUM_SETTINGS = {"palette_layout": {"horizontal", "vertical", "hidden"}}


def get_setting(key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


@app.get("/api/settings")
def settings():
    rows = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM app_settings")}
    # BOOL_SETTINGS は全て未設定時「有効」がデフォルト (get_setting(key, "1") と揃える)。
    # rows に無いキーを単に省略すると、フロントの初期表示が false 相当になり
    # 実際のデフォルト挙動 (有効) と食い違ってしまうため、ここで明示的に補う
    result = {k: rows.get(k, "1") == "1" for k in BOOL_SETTINGS}
    # 旧 show_palette（真偽値）は palette_layout が未保存のときだけ読む
    if "palette_layout" in rows and rows["palette_layout"] in ENUM_SETTINGS["palette_layout"]:
        result["palette_layout"] = rows["palette_layout"]
    elif rows.get("show_palette") == "0":
        result["palette_layout"] = "hidden"
    else:
        result["palette_layout"] = "horizontal"
    known = BOOL_SETTINGS | set(ENUM_SETTINGS) | {"show_palette"}
    result.update({k: v for k, v in rows.items() if k not in known})
    return result


@app.patch("/api/settings")
def patch_settings(body: dict = Body(...)):
    with _db_write:
        for key, value in body.items():
            if key in BOOL_SETTINGS:
                stored = "1" if value else "0"
            elif key in ENUM_SETTINGS:
                if value not in ENUM_SETTINGS[key]:
                    raise HTTPException(422, f"invalid value for {key}")
                stored = value
            else:
                raise HTTPException(422, f"unknown setting: {key}")
            db.execute("INSERT OR REPLACE INTO app_settings VALUES (?,?)",
                       (key, stored))
        db.commit()
    return settings()


@app.post("/api/shutdown")
def shutdown():
    """アプリを終了する (exe化ステップ5: console=Falseでウィンドウを閉じる
    終了操作ができないため、UIから明示的に終了する手段として追加)。

    レスポンスを確実に返してからプロセスを終了させるため、別スレッドで
    少し待ってから os._exit する。SQLite は WAL モードで途中終了に対して
    安全なため、明示的なクリーンアップ(close等)は不要
    """
    def _exit_soon():
        time.sleep(0.3)
        os._exit(0)
    threading.Thread(target=_exit_soon, daemon=True).start()
    return {"ok": True}


# ================================================================= index ====

def _start_scan_thread(root_id: int | None = None, wait: bool = False) -> None:
    def run():
        # スキャン専用の接続を使う。API ハンドラと接続を共有すると
        # 互いのトランザクションに commit が割り込む (WAL でも接続内は共有) ため
        sdb = open_db(DATA_DIR)
        try:
            scanner.scan_all(sdb, DATA_DIR, root_id, vstore, wait=wait)
        finally:
            sdb.close()
    threading.Thread(target=run, daemon=True).start()


@app.on_event("startup")
def scan_on_startup():
    """スキャンは起動時 (本設定で無効化可) と手動ボタンのみ (ユーザ決定の仕様)。

    バックアップ/復元の排他ロックが残っていることは通常あり得ないが、
    念のため is_busy のときは起動スキャンをスキップする。
    """
    if backup_mod.is_busy():
        log.warning("skipping startup scan: backup/restore busy")
        return
    if get_setting("scan_on_startup", "1") == "1":
        _start_scan_thread()


# ================================================================ backup ====

BACKUP_TMP_DIR = DATA_DIR / "tmp"  # Xアーカイブ取り込みと共用の一時領域
BACKUP_UPLOAD_CHUNK = 1 << 20


def _reject_if_backup_busy() -> None:
    """スキャン開始など、フルバックアップ/復元と同時に走らせたくない操作のゲート。"""
    if backup_mod.is_busy():
        op = backup_mod.current_op() or "backup"
        raise HTTPException(
            409, f"{op} in progress - try again after it finishes")


@app.post("/api/backup/full")
def backup_full():
    """データディレクトリ全体 (DB+FAISS索引+サムネ/プレビュー+poi.db等) をzipで
    ダウンロード返却する。/api/export/dataset と同じ「一時ファイルに書いてから
    FileResponse+BackgroundTaskで削除」パターン (backup.py 参照)。

    作成中は is_busy() が真になりスキャン開始を拒否する (FAISS/thumbs が
    途中で書き換わってちぐはぐなzipになるのを防ぐ)。
    """
    if scanner.STATUS.running:
        raise HTTPException(409, "scan running - try again after it finishes")
    if not backup_mod.try_acquire("backup"):
        raise HTTPException(409, "backup or restore already in progress")
    vstore.save()  # メモリ上の最新FAISS索引をディスクへ反映してからzipに含める
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    fd, tmp_name = tempfile.mkstemp(prefix=f"okudana-backup-{ts}-", suffix=".zip")
    os.close(fd)
    out_path = Path(tmp_name)
    try:
        backup_mod.build_full_backup(DATA_DIR, out_path)
    except Exception as ex:
        out_path.unlink(missing_ok=True)
        raise HTTPException(500, f"backup failed: {ex}")
    finally:
        backup_mod.release()
    return FileResponse(
        out_path, media_type="application/zip", filename=f"okudana-backup-{ts}.zip",
        background=BackgroundTask(out_path.unlink, missing_ok=True),
    )


@app.post("/api/backup/full-restore")
async def backup_full_restore(file: UploadFile = File(...)):
    """アップロードされたバックアップzipで復元する (/api/archive/import と同じ
    「チャンクでディスクへ書いてからバックグラウンドスレッドで処理」パターン)。

    アップロード自体はこのリクエストの中で完了させる (multipartボディを受け切る
    以上避けられない) が、実際の退避/展開はバックグラウンドスレッドに渡して
    即座に {"started": true} を返す。進捗は GET /api/backup/full-restore-status
    をポーリングする。復元成功後、このスレッドがプロセス終了をスケジュールし
    Docker の restart policy による再起動を待つ (backup.py の run_full_restore
    自体は os._exit を呼ばない — プロセス管理はここ main.py の責務)。

    try_acquire 時点で STATUS.phase=uploading になり、スキャン開始は is_busy()
    で拒否される。アップロードサイズは OKUDANA_BACKUP_MAX_UPLOAD_BYTES
    (既定 32GiB、0 以下で無制限) で上限する。
    """
    if scanner.STATUS.running:
        raise HTTPException(409, "scan running - try again after it finishes")
    if not backup_mod.try_acquire("restore"):
        return {"started": False, "reason": "backup or restore already running"}
    tmp_path = BACKUP_TMP_DIR / f"full_restore_{uuid.uuid4().hex}.zip"
    try:
        BACKUP_TMP_DIR.mkdir(parents=True, exist_ok=True)
        written = 0
        with open(tmp_path, "wb") as f:
            while chunk := await file.read(BACKUP_UPLOAD_CHUNK):
                written += len(chunk)
                if _BACKUP_MAX_UPLOAD > 0 and written > _BACKUP_MAX_UPLOAD:
                    raise HTTPException(
                        413,
                        f"backup upload exceeds limit "
                        f"({_BACKUP_MAX_UPLOAD} bytes); set "
                        f"OKUDANA_BACKUP_MAX_UPLOAD_BYTES to raise it",
                    )
                f.write(chunk)

        def run():
            try:
                backup_mod.run_full_restore(DATA_DIR, tmp_path, db)
            finally:
                tmp_path.unlink(missing_ok=True)
            if backup_mod.STATUS.phase == "done":
                def _exit_soon():
                    time.sleep(0.3)
                    os._exit(0)
                threading.Thread(target=_exit_soon, daemon=True).start()
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        backup_mod.release()
        tmp_path.unlink(missing_ok=True)
        raise
    return {"started": True}


@app.get("/api/backup/full-restore-status")
def backup_full_restore_status():
    return backup_mod.STATUS.snapshot()


@app.post("/api/export/dataset")
def export_dataset(body: dict = Body(default={})):
    """人手タグ付け済み写真をJSONL+画像zipとしてエクスポート (教師/評価データセット化)。

    photo_tags.verified!=0 (人手確定/否認済み) のタグを持つ写真のみが対象
    (dataset_export.py 参照)。数百〜数千枚規模を想定し、既存の単体写真書き出し
    と同じ直接応答パターンで同期即時ダウンロードとして返す。

    zipはOSの一時ディレクトリ (data/ ボリュームの外) に作り、レスポンス送信完了後に
    BackgroundTaskで削除する — コンテナ内にダウンロード後のデータを残さないため。
    """
    from .dataset_export import build_dataset_zip
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    fd, tmp_name = tempfile.mkstemp(prefix=f"dataset-{ts}-", suffix=".zip")
    os.close(fd)
    out_path = Path(tmp_name)
    try:
        summary = build_dataset_zip(
            db, DATA_DIR, out_path,
            include_negatives=body.get("include_negatives", True),
            include_bird_detail=body.get("include_bird_detail", True),
        )
    except Exception as ex:
        out_path.unlink(missing_ok=True)
        raise HTTPException(500, f"dataset export failed: {ex}")
    if summary["photos"] == 0:
        out_path.unlink(missing_ok=True)
        raise HTTPException(404, "no verified (confirmed/rejected) tags to export")
    return FileResponse(
        out_path, media_type="application/zip", filename=f"dataset-{ts}.zip",
        background=BackgroundTask(out_path.unlink, missing_ok=True),
    )


# ================================================================== geo =====

@app.get("/api/geo/poi-status")
def poi_status():
    """POI データの取得状況 (設定画面で表示)。"""
    from .geo import poi_status as _status
    return _status()


@app.post("/api/geo/refresh-poi")
def refresh_poi():
    """POI データ更新後、GPS を持つ全写真に場所名を再適用する (画像の再解析なし)。

    運用フロー: 設定画面で地域を取得/更新 (または tools/build_poi_db.py) → 本エンドポイント。
    """
    from .fts import update_fts
    from .geo import invalidate_poi_db, reverse_geocode
    invalidate_poi_db()  # 更新された poi.db を開き直す

    rows = db.execute(
        """SELECT e.photo_id, e.gps_lat, e.gps_lon, e.gps_img_direction
           FROM exif e JOIN photos p ON p.id = e.photo_id
           WHERE p.deleted = 0 AND e.gps_lat IS NOT NULL""").fetchall()
    updated = 0
    # reverse_geocode (CPU + poi.db I/O) は _db_write ロックの外で1枚ずつ呼び、
    # 書き込みだけを写真ごとに短く lock する。全件を1つの with _db_write で
    # 囲むと、写真が多い場合に数分間 DB 全体 (サムネイル表示・検索含む) が
    # 固まる上、途中でクラッシュすると commit 前の分が全て失われる
    for r in rows:
        cur = db.execute("SELECT poi_source FROM geo WHERE photo_id=?",
                         (r["photo_id"],)).fetchone()
        if cur and cur["poi_source"] == "manual":
            continue  # 手動修正は保持
        g = reverse_geocode(r["gps_lat"], r["gps_lon"], r["gps_img_direction"])
        if not g:
            continue
        with _db_write:
            db.execute(
                "INSERT OR REPLACE INTO geo "
                "(photo_id, country, prefecture, city, poi_name, poi_conf, "
                " poi_alt, poi_source) VALUES (?,?,?,?,?,?,?,'osm_nearby')",
                (r["photo_id"], g["country"], g["prefecture"], g["city"],
                 g["poi_name"], g["poi_conf"], g["poi_alt"]))
            update_fts(db, r["photo_id"])
            db.commit()
        updated += 1
    return {"photos_with_gps": len(rows), "updated": updated}


@app.get("/api/geo/countries")
def geo_countries():
    """国一覧。写真が多い国が先。同数は名前順。未知のコードも名前なしで残す。"""
    from .countries import COUNTRIES
    counts = {
        r["country"]: r["c"]
        for r in db.execute(
            """SELECT g.country AS country, COUNT(*) AS c
               FROM geo g JOIN photos p ON p.id = g.photo_id
               WHERE p.deleted=0 AND g.country IS NOT NULL AND g.country != ''
               GROUP BY g.country"""
        )
    }
    items = [
        {"code": code, "name": name, "photo_count": counts.get(code, 0)}
        for code, name in COUNTRIES.items()
    ]
    for code, c in counts.items():
        if code not in COUNTRIES:
            items.append({"code": code, "name": code, "photo_count": c})
    items.sort(key=lambda x: (-x["photo_count"], x["name"]))
    return items


@app.get("/api/geo/countries/{code}/regions")
def geo_country_regions(code: str):
    """国の中の地域 (admin_level=4)。国全体の要素は返さない。"""
    from . import poi_fetch
    try:
        return poi_fetch.list_regions(code)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except Exception as e:
        log.warning("region list failed: %s", e)
        msg = str(e)
        if len(msg) > 180:
            msg = msg[:180]
        raise HTTPException(502, f"地域一覧の取得に失敗しました: {msg}") from e


@app.get("/api/geo/prefectures")
def geo_prefectures():
    """都道府県名の一覧。未取得バナーと互換用。設定の取得フォームは国と地域を使う。"""
    from .poi_fetch import PREF_ISO
    return list(PREF_ISO.keys())


@app.get("/api/geo/missing-prefectures")
def missing_prefectures():
    """写真の撮影地に含まれるが POI 未取得の日本の都道府県 (件数付き)。

    提案バナー用。国外の admin1（"California" など）は保存キーと一致しないので出さない。
    """
    from .poi_fetch import PREF_ISO, open_poi_db
    have = db.execute(
        """SELECT g.prefecture, count(*) AS c FROM geo g
           JOIN photos p ON p.id = g.photo_id
           WHERE p.deleted=0 AND g.prefecture IS NOT NULL AND g.prefecture != ''
           GROUP BY g.prefecture ORDER BY c DESC"""
    ).fetchall()
    pdb = open_poi_db()
    try:
        fetched = {r["pref"] for r in pdb.execute("SELECT pref FROM poi_meta")}
    finally:
        pdb.close()
    return [{"prefecture": r["prefecture"], "photo_count": r["c"]}
            for r in have
            if r["prefecture"] in PREF_ISO and r["prefecture"] not in fetched]


@app.post("/api/geo/poi/fetch")
def fetch_poi(body: dict = Body(...)):
    """1地域の POI を Overpass API から取得し DB へ格納する (バックグラウンド)。

    `{pref}` は日本の都道府県名。`{iso, name}` は ISO 3166-2。
    国コードだけ（`US` など）は 422。国全体の取得はしない。
    """
    from . import poi_fetch
    pref = (body.get("pref") or "").strip()
    iso = (body.get("iso") or "").strip()
    name = (body.get("name") or "").strip()
    try:
        if pref:
            target = poi_fetch.resolve_fetch_target(pref=pref)
        elif iso:
            target = poi_fetch.resolve_fetch_target(iso=iso, name=name or None)
        else:
            raise ValueError("pref or iso is required")
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return poi_fetch.fetch_and_store(
        target["pref"], label=target["label"], iso=target["iso"])


@app.get("/api/geo/poi/fetch-status")
def poi_fetch_status():
    from . import poi_fetch
    return poi_fetch.STATUS.snapshot()


@app.delete("/api/geo/poi/prefecture/{pref}")
def delete_poi_prefecture(pref: str):
    """指定都道府県のPOIデータを削除する (取得のやり直し・不要データの整理用)。"""
    from .geo import invalidate_poi_db
    from .poi_fetch import delete_pref, open_poi_db
    pdb = open_poi_db()
    try:
        n = delete_pref(pdb, pref)
    finally:
        pdb.close()
    invalidate_poi_db()
    return {"removed": n}


@app.get("/api/geo/poi/search")
def search_poi(q: str = "", limit: int = 20):
    """POI名でオートコンプリート検索 (写真の場所編集で使用)。"""
    from .poi_fetch import open_poi_db, search_pois
    pdb = open_poi_db()
    try:
        return search_pois(pdb, q, limit) if q else []
    finally:
        pdb.close()


@app.get("/api/geo/poi/custom")
def list_custom_poi():
    """ユーザが手動追加したカスタム地点の一覧 (設定画面の管理用)。"""
    from .poi_fetch import open_poi_db
    pdb = open_poi_db()
    try:
        rows = pdb.execute(
            "SELECT id, name, lat, lon FROM pois WHERE pref='manual' ORDER BY name"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        pdb.close()


@app.post("/api/geo/poi")
def add_poi(body: dict = Body(...)):
    """ユーザによるカスタム地点の手動追加。近傍検索(poi_lookup)に自動的に反映される。"""
    from .geo import invalidate_poi_db
    from .poi_fetch import add_manual_poi, open_poi_db
    name = (body.get("name") or "").strip()
    try:
        lat, lon = float(body["lat"]), float(body["lon"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "lat/lon must be numbers")
    if not name:
        raise HTTPException(422, "name required")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise HTTPException(422, "lat/lon out of range")
    pdb = open_poi_db()
    try:
        poi_id = add_manual_poi(pdb, name, lat, lon)
    finally:
        pdb.close()
    invalidate_poi_db()
    return {"id": poi_id, "name": name, "lat": lat, "lon": lon}


@app.delete("/api/geo/poi/{poi_id}")
def delete_poi_endpoint(poi_id: int):
    from .geo import invalidate_poi_db
    from .poi_fetch import delete_poi, open_poi_db
    pdb = open_poi_db()
    try:
        ok = delete_poi(pdb, poi_id)
    finally:
        pdb.close()
    if not ok:
        raise HTTPException(404, "poi not found")
    invalidate_poi_db()
    return {"ok": True}


@app.patch("/api/photos/{photo_id}/place")
def set_photo_place(photo_id: int, body: dict = Body(...)):
    """写真1枚の場所名を手動で上書き/解除する。

    poi_name を指定 → geo.poi_source='manual' として固定（以後の POI 再適用で上書きされない）。
    poi_name を null/省略 → 自動判定に戻す（現在の GPS で reverse_geocode を再実行）。
    """
    from .fts import update_fts
    from .geo import reverse_geocode
    p = _photo_or_404(photo_id)
    poi_name = body.get("poi_name")
    # reverse_geocode (CPU + poi.db I/O) は _db_write ロックの外で行う。
    # ロックを持ったまま呼ぶと他のAPIリクエスト (サムネイル表示・検索等) が
    # その間ブロックされる (main.py の db は全リクエストで共有する1接続のため)
    g = None
    if not poi_name:
        e = db.execute("SELECT gps_lat, gps_lon, gps_img_direction FROM exif "
                       "WHERE photo_id=?", (photo_id,)).fetchone()
        if e and e["gps_lat"] is not None:
            g = reverse_geocode(e["gps_lat"], e["gps_lon"], e["gps_img_direction"])
    with _db_write:
        if poi_name:
            existing = db.execute(
                "SELECT country, prefecture, city FROM geo WHERE photo_id=?",
                (photo_id,)).fetchone()
            db.execute(
                "INSERT INTO geo (photo_id, country, prefecture, city, poi_name, "
                " poi_conf, poi_alt, poi_source) VALUES (?,?,?,?,?,1.0,NULL,'manual') "
                "ON CONFLICT(photo_id) DO UPDATE SET poi_name=excluded.poi_name, "
                " poi_conf=1.0, poi_alt=NULL, poi_source='manual'",
                (photo_id, existing["country"] if existing else None,
                 existing["prefecture"] if existing else None,
                 existing["city"] if existing else None, poi_name.strip()))
        elif g:
            db.execute(
                "INSERT OR REPLACE INTO geo (photo_id, country, prefecture, "
                " city, poi_name, poi_conf, poi_alt, poi_source) "
                "VALUES (?,?,?,?,?,?,?,'osm_nearby')",
                (photo_id, g["country"], g["prefecture"], g["city"],
                 g["poi_name"], g["poi_conf"], g["poi_alt"]))
        else:
            # GPSが無い、またはGPSはあっても自動判定に失敗した場合。
            # どちらのケースでも手動設定(poi_source='manual')を確実に解除する
            # (以前はGPSありかつ自動判定失敗の場合だけ何もせず手動設定が
            # 残ってしまい、「自動に戻す」を押しても反映されなかった)
            db.execute(
                "UPDATE geo SET poi_name=NULL, poi_conf=NULL, poi_source=NULL "
                "WHERE photo_id=?", (photo_id,))
        update_fts(db, photo_id)
        db.commit()
    row = db.execute("SELECT * FROM geo WHERE photo_id=?", (photo_id,)).fetchone()
    return dict(row) if row else {"photo_id": photo_id, "poi_name": None}


@app.post("/api/index/scan")
def start_scan(body: dict = Body(default={})):
    """手動スキャン開始。root_id 指定でそのフォルダだけ再スキャン。"""
    if scanner.STATUS.running:
        return {"started": False, "reason": "scan already running"}
    if backup_mod.is_busy():
        return {"started": False, "reason": "backup or restore in progress"}
    root_id = body.get("root_id")
    if root_id is not None:
        if not db.execute("SELECT 1 FROM roots WHERE id=?", (root_id,)).fetchone():
            raise HTTPException(404, "root not found")
    _start_scan_thread(root_id)
    return {"started": True, "root_id": root_id}


@app.post("/api/index/cancel")
def cancel_scan():
    """実行中スキャンに停止を要求する。処理済みは保持、未処理は次回スキャンで再開。

    未処理の写真は index_state='pending'（新規/更新）または旧 ml_version のまま
    残るため、次のスキャンで自動的に再キューされる (中断＝一時停止)。
    """
    if not scanner.STATUS.running:
        return {"cancelled": False, "reason": "no scan running"}
    scanner.STATUS.cancel_requested = True
    return {"cancelled": True}


def _rebuild_vectors() -> dict:
    """未削除写真の id 集合でベクトル索引を作り直す (重複・不要ベクトル除去)。

    スキャン中は faiss_pending flush と競合し未反映ベクトルを失いうるため実行しない。
    バックアップ/復元中も FAISS ファイルが rename/展開されるため実行しない。
    ここでは例外にせずスキップを示す dict を返す。
    呼び出し元の意図次第で 409 にするか無視するかを選べる。
    """
    if scanner.STATUS.running:
        return {"skipped": True, "reason": "scan running"}
    if backup_mod.is_busy():
        return {"skipped": True, "reason": "backup or restore in progress"}
    valid = {r["id"] for r in db.execute("SELECT id FROM photos WHERE deleted=0")}
    return vstore.rebuild(valid)


@app.post("/api/index/rebuild-vectors")
def rebuild_vectors():
    result = _rebuild_vectors()
    if result.get("skipped"):
        raise HTTPException(409, f"{result['reason']} - try again after it finishes")
    return result


@app.get("/api/index/status")
def index_status():
    from .detector import detector
    total = db.execute(
        "SELECT count(*) AS c FROM photos WHERE deleted=0 AND index_state='complete'"
    ).fetchone()["c"]
    return scanner.STATUS.snapshot() | {
        "indexed_total": total,
        "version": __version__,
        "vectors": vstore.count,
        "ml_available": ml.runtime.available,
        # 実際に使われている実行プロバイダ (CUDAExecutionProvider=GPU / CPUExecutionProvider=CPU)。
        # 各モデルは初回使用時まで遅延ロードのため、未使用のうちは null (UIは「未使用」表示)
        "providers": {
            "siglip_text": ml.runtime.text_provider,
            "siglip_vision": ml.runtime.vision_provider,
            "yolo": detector.active_provider,
        },
        # コンテナ実行かどうか。フロントはこれでreveal/エクスプローラ関連UIの表示を切り替える
        "in_docker": IN_DOCKER,
        # フルバックアップ作成中または復元中。UIがスキャン状態と独立してボタンを止められる
        "backup_busy": backup_mod.is_busy(),
        "backup_op": backup_mod.current_op(),
    }


# ================================================================ static ====

app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
