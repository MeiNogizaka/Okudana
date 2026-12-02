# Okudana REST API 仕様

- Base URL: `http://127.0.0.1:8686/api`
- 認証: **未実装**。OkudanaはDocker配布で、公開範囲は`docker-compose.yml`の`ports:`
  マッピングで制御する (既定は127.0.0.1のみ)。LAN/インターネット公開時のアクセス制御は
  利用者側の責任 (リバースプロキシでの認証・VPN等)。詳細は docs/docker.md 参照
- エラー形式: FastAPI 標準の `HTTPException` をそのまま使用 → `{ "detail": "エラーメッセージ" }`。

## エンドポイント一覧

| Method | Path | 概要 |
|---|---|---|
| GET | `/search` | ハイブリッド検索（自然言語 + フィルタ）。`order=asc\|desc` で時系列並び順切替。`posted=true\|false` で投稿リンク（プラットフォーム問わず）の有無を絞り込み（省略時は全件）。`exported=true\|false` で書き出し済みか否かを絞り込み（省略時は全件）。`exported=true` かつ `q` が空（ブラウズ時）は撮影日時ではなく書き出し日時で並び替え（`order` で新しい順/古い順を切替、既定は最近書き出した順） |
| POST | `/search/by-image` | 画像類似検索・原本特定（multipart） |
| GET | `/photos/{id}` | 写真詳細（EXIF・タグ・検出・OCR・GEO・カラーパレット） |
| GET | `/photos/{id}/thumb` | サムネ WebP。クライアント側（`thumb_url`）が `?h={xxhash}` を付与する（内容アドレス化。サーバは `h` を検証・要求しない＝無くても200を返すが、同じ id でも中身が変わればハッシュも変わるURLにしないと `Cache-Control: immutable` で古い画像がキャッシュに残る） |
| GET | `/photos/{id}/preview` | 1600px プレビュー WebP。thumb と同様、クライアント側で `?h={xxhash}` を付与する（サーバ未検証） |
| GET | `/photos/{id}/file` | 原本ファイル |
| POST | `/photos/{id}/open-in-explorer` | OS のファイルマネージャで場所を開く (Dockerコンテナ実行時は501) |
| POST | `/photos/{id}/export` | 切り出し + 下余白 + 縁 + 撮影情報 + 透かし + メタデータ除去で書き出し。成功時 `photos.exported_at` を更新（書き出しファイル自体は永続化しない。「いつ書き出したか」のメタ情報のみ記録し、`/search` の `exported` バッジ表示に使う）。`export_region_auto` がオン（既定）で、切り出しが画像全体でないときは、その範囲と縁と下余白と撮影情報を写真の最新3件へ残す。同じ範囲の再書き出しは縁と下余白と撮影情報も更新する。応答ヘッダ `X-Okudana-Export-Region` は `insert` / `replace` / `touch` / `skip` / `full` / `off` / `nosize` / `error` |
| GET | `/photos/{id}/export-facts` | 書き出し画面用の撮影情報。値が有る項目だけ `{date, camera, lens, focal, aperture, shutter, iso, software}`。文字列は書き出しファイルと同じ。日付は DB の撮影日時を優先し、編集ソフトはファイルの EXIF から読む |
| GET | `/photos/{id}/export-regions` | その写真の切り出し記録（最大3枠）。`slot`・正規化 `x,y,w,h`・記録時の `src_w,src_h`・`memo`・`locked`（0/1）・`frame_width`（各辺px。0は縁なし）・`frame_color`（`#rrggbb`。縁なしは空）・`margin_width`（下余白px。0はなし）・`margin_color`（`#rrggbb`。なしは空。縁があるときは縁と同じ色）・`info_fields`（選んだ項目をカンマ区切り。空は載せない）・`info_place`（`margin` か `frame`。空は載せない。余白があるときの文字は余白と下の枠の全体）。開いた直後の枠（ブラウザが1つ覚える連射用）とは別 |
| PUT | `/photos/{id}/export-regions/{slot}` | 今の範囲とメモと縁と下余白と撮影情報をその枠へ保存。`slot` は 1–3。`{x,y,w,h,src_w,src_h,memo,frame,margin,info}`。`frame` と `margin` は `{width,color}` か `null`。`info` は `{fields, place, font}` か `null`。記録に残るのは項目と場所で、書体は残さない。メモは200字まで。保存した写真の全文索引を更新する（再スキャンはしない。撮影情報の文字列は索引に入れない）。ロック中は 409 |
| PATCH | `/photos/{id}/export-regions/{slot}` | `{locked: true\|false}` でロックを付け外し（1写真1件。付けると他の枠のロックは外れる）。`{memo}` はその枠のメモだけを変える（枠の時刻は動かさない）。枠が無いときは 404 |
| DELETE | `/photos/{id}/export-regions/{slot}` | その枠を削除し、メモを全文索引から外す。ロック中は 409 |
| POST | `/export/external` | ライブラリ外の画像を一時受け取り（multipart の `file`）。索引にも `data/` にも残さない。応答は `{token, width, height, name, facts}`。`facts` は `GET /photos/{id}/export-facts` と同じ形で、ファイルの EXIF から作る |
| GET | `/export/external/{token}/preview` | 上の一時画像のプレビュー WebP（EXIF 向き補正・RAW は埋め込みプレビュー後） |
| POST | `/export/external/{token}` | 一時画像を `/photos/{id}/export` と同じ手順で書き出す。`exported_at` は更新しない |
| DELETE | `/export/external/{token}` | 一時画像を破棄する（書き出し画面を閉じたとき） |
| PATCH | `/photos/{id}/place` | 写真1枚の場所名を手動で上書き/解除（`poi_name:null` で自動判定に戻す） |
| POST | `/photos/{id}/tags` | 手動タグ追加 |
| DELETE | `/photos/{id}/tags/{tagId}` | タグ削除（手動）/ 否認（自動） |
| PATCH | `/photos/{id}/tags/{tagId}` | 自動タグの確定(1)/否認(-1)/取り消し(0) |
| GET | `/tags?q=` | タグオートコンプリート |
| POST | `/photos/{id}/posts` | SNS投稿リンクを追加 `{url, platform?, platform_label?, note?, posted_at?}`。`platform` は `x`(既定)\|`instagram`\|`other`、`other` の時のみ `platform_label` を保存。X公式oEmbedでのキャプション取得は `platform=x` の時のみベストエフォートで実行（失敗しても登録は続行）。応答に `duplicate_warnings`（類似度の高い投稿済み写真、下記参照） |
| DELETE | `/photos/{id}/posts/{postId}` | SNS投稿リンクを削除 |
| GET | `/photos/{id}/posts/similar` | この写真と類似度が高く、既に投稿済みの写真一覧（プラットフォーム問わず。重複投稿の警告用。ML未対応/未ベクトル化なら空配列） |
| GET | `/roots` | 走査ルート一覧（`photo_count`・`recursive` 付き） |
| POST | `/roots` | ルート追加（`recursive` で再帰/直下のみ指定。追加分を即インデックス） |
| DELETE | `/roots/{id}` | ルートをインデックスから除外（ファイルには触れない。スキャン中は 409） |
| POST | `/index/scan` | 手動スキャン開始（`{root_id?}` 省略時全体。指定フォルダのみの再スキャンにも使用） |
| POST | `/index/cancel` | 実行中スキャンに停止を要求（未処理分は次回スキャンで自動再開） |
| GET | `/index/status` | 進捗スナップショット（`total`・`eta_seconds`・`rate_per_min`・`cancel_requested`・`cancelled` 等。UI は 2 秒ポーリング） |
| POST | `/index/rebuild-vectors` | ベクトル索引を再構築（重複・削除済みベクトルを除去） |
| GET | `/settings` / PATCH `/settings` | アプリ設定。真偽値は `scan_on_startup`、`palette_note`、`export_region_auto`（未設定は `true`。書き出した切り出しを最新3件として残す）。`palette_layout` は `horizontal`（既定）/ `vertical` / `hidden`。旧 `show_palette=0` だけが残っている場合は `hidden` として読む |
| POST | `/shutdown` | アプリを終了する（設定画面の「終了」ボタンから呼ばれる。応答を返してから `os._exit()`。Dockerでは`docker stop`と実質等価だが、UIからの明示終了手段として維持） |
| GET | `/geo/poi-status` | OSM POI の取得状況。`prefs[]` は `pref`（保存キー）・`label`（表示名、日本は null）・件数・取得日。`pref="manual"` はカスタム地点 |
| POST | `/geo/refresh-poi` | POI 更新後、GPS 持ち全写真へ場所名を再適用（画像再解析なし） |
| GET | `/geo/countries` | 国一覧 `[{code, name, photo_count}]`。写真が多い順、同数は名前順。未知の国コードは `name` にコードを入れる |
| GET | `/geo/countries/{code}/regions` | その国の地域 `[{iso, name, key}]`（OSM `admin_level=4` / ISO 3166-2）。日本はネットワークなしの47都道府県で、`key` は都道府県名。他国の `key` は ISO コード。国全体の要素は無い。不明な国は 422、Overpass 失敗は 502 |
| GET | `/geo/prefectures` | 都道府県名 47件（未取得バナーと互換。設定の取得フォームは国と地域を使う） |
| GET | `/geo/missing-prefectures` | 写真の撮影地にあり POI 未取得の**日本の都道府県**だけ（`photo_count` 付き）。国外の admin1 名は出さない |
| POST | `/geo/poi/fetch` | 1地域を取得（バックグラウンド）。`{pref}` は日本の都道府県名。`{iso, name}` は ISO 3166-2（`name` は表示用）。`US` や `JP` のような国コードだけは 422（国全体は取得しない。理由は [data-schema.md](data-schema.md) の POI 節） |
| GET | `/geo/poi/fetch-status` | POI 取得の進捗（`running`・`pref`・`error`）。`pref` は進行中の表示名 |
| DELETE | `/geo/poi/prefecture/{pref}` | 保存キー（都道府県名、または `US-CA` のような ISO コード）の POI を削除 |
| GET | `/geo/poi/search?q=` | POI 名でオートコンプリート検索 |
| GET | `/geo/poi/custom` | ユーザ手動追加したカスタム地点の一覧 |
| POST | `/geo/poi` | カスタム地点を手動追加 `{name, lat, lon}`（近傍検索に自動反映） |
| DELETE | `/geo/poi/{id}` | 個別 POI（カスタム/取得済み問わず）を削除 |
| GET | `/export/options` | 書き出しダイアログのフォント選択肢一覧（`export.FONTS` が定義元） |
| POST | `/export/dataset` | 人手タグ付け済み写真をJSONL+画像zipで書き出す（教師/評価データセット化。`{include_negatives?, include_bird_detail?}`、既定どちらもtrue） |
| POST | `/backup/full` | データディレクトリ全体（DB+FAISS索引+サムネ/プレビュー+poi.db等）をzipでダウンロード（下記参照） |
| POST | `/backup/full-restore` | アップロードしたバックアップzipで復元開始（バックグラウンド実行、multipart。下記参照） |
| GET | `/backup/full-restore-status` | 復元の進捗（`running`・`phase`・`error`） |
| POST | `/archive/import` | Xデータアーカイブ(zip)をアップロードし取り込み開始（バックグラウンド実行、multipart。`date_from`/`date_to` (YYYY-MM-DD、任意) で投稿日を絞り込み可） |
| GET | `/archive/import-status` | 取り込み進捗・レビュー待ち候補一覧（`phase`, `done`/`total`, `candidates[]`） |
| POST | `/archive/import/confirm` | レビューで確認した候補を `photo_posts` へ確定登録 `{accepted:[{photo_id,tweet_id}]}` |
| POST | `/archive/import/dismiss` | レビュー待ち候補を何も確定せず破棄 |
| GET | `/archive/suggested-date-from` | 次回取り込みの `date_from` の目安（リンク済み投稿の最新日 − 3日）を返す |

---

## GET /search

| Query | 型 | 説明 |
|---|---|---|
| `q` | string | 自然言語クエリ（省略時はフィルタのみで全件ブラウズ）。タグ、OCR、地名、投稿キャプションに加え、切り出し枠のメモも対象 |
| `date_from` / `date_to` | ISO8601 | 撮影日時範囲 |
| `bbox` | `minLon,minLat,maxLon,maxLat` | GPS 矩形 |
| `place` | string | 地名（都道府県/市区町村/POI 部分一致） |
| `camera` | string(csv) | カメラ機種 |
| `ext` | string(csv) | 拡張子 |
| `tags` | string(csv) | タグ AND 条件 |
| `mode` | `hybrid`(既定) / `text` / `vector` | 検索モード |
| `order` | `desc`(既定) / `asc` | 時系列の並び順。**`q` が空（ブラウズ時）のみ有効**。`q` 指定時（ハイブリッド/テキスト/ベクトル検索）は RRF ランキングを優先するため無視される |
| `limit` / `offset` | int / int | ページング（既定 100。`next_cursor` は次の offset 値） |

**200 応答**

```json
{
  "items": [
    {
      "id": 12345,
      "thumb_url": "/api/photos/12345/thumb?h=a1b2c3d4e5f6a7b8",
      "taken_at": "2025-11-03T07:12:44",
      "width": 6000, "height": 4000, "ext": "jpg",
      "filename": "DSC01234.jpg",
      "top_tags": ["カワセミ", "鳥", "青い鳥"],
      "posted": false,
      "exported": false
    }
  ],
  "total_estimate": 143,
  "next_cursor": "100",
  "suggested_filters": []
}
```

`suggested_filters` はクエリ解析によるフィルタ候補（将来対応。現状は常に空配列）。

## POST /search/by-image

`multipart/form-data`: `image`（必須）, `limit`（既定 30）

```json
{
  "exact": [
    { "id": 12345, "thumb_url": "...", "path": "/photos/2025/11/DSC01234.ARW",
      "hamming": 4, "score": 0.98 }
  ],
  "similar": [
    { "id": 12377, "thumb_url": "...", "score": 0.83 }
  ]
}
```

`exact` = pHash ハミング距離 ≤ 10（SNS 再圧縮画像から原本特定するケース）。`similar` = 意味的類似。

## GET /photos/{id}

```json
{
  "id": 12345,
  "path": "/photos/2025/11/DSC01234.ARW",
  "taken_at": "2025-11-03T07:12:44",
  "size": 24812544, "width": 6000, "height": 4000,
  "exif": {
    "camera_make": "SONY", "camera_model": "ILCE-7M4",
    "lens_model": "FE 200-600mm F5.6-6.3 G OSS",
    "focal_length_mm": 600, "f_number": 6.3, "shutter_speed": "1/1600", "iso": 1600,
    "gps": { "lat": 35.0116, "lon": 135.7681, "direction": 210.5 }
  },
  "geo": { "prefecture": "京都府", "city": "京都市", "poi_name": "鴨川デルタ",
           "poi_conf": 0.9, "poi_source": "osm_nearby" },
  "detections": [
    { "label": "bird", "conf": 0.94, "bbox": [0.42, 0.31, 0.18, 0.22],
      "bird": { "species_ja": "カワセミ", "species_sci": "Alcedo atthis",
                "conf": 0.91, "confirmed": false,
                "topk": [["カワセミ", 0.91], ["ヤマセミ", 0.04], ["ブッポウソウ", 0.02]] } }
  ],
  "ocr": [],
  "tags": [
    { "id": 7,  "name": "カワセミ", "kind": "species", "source": "bird", "conf": 0.91, "verified": 0 },
    { "id": 21, "name": "お気に入り", "kind": "manual", "source": "user", "verified": 1 }
  ],
  "posts": [
    { "id": 1, "url": "https://x.com/example/status/123", "posted_at": null,
      "caption_snippet": "鴨川で見かけたカワセミ", "source": "manual",
      "platform": "x", "platform_label": null, "note": null,
      "created_at": "2026-07-11 04:40:25" }
  ],
  "palette": [
    { "hex": "#3A6B4C", "ratio": 0.42, "name": "緑",
      "temperature": "涼しさがある", "weight": "重くも軽くもない", "activity": "穏やか",
      "hue_note": null }
  ]
}
```

`palette` は未作成なら `null`。`ratio` は画素の割合で、端の色を捨てるため合計が 1 未満になることがある。`hue_note` は白・黒・茶・桃、および明るくない灰では文字列になる。それ以外の色相は彩度が十分なときだけ文字列で、薄い色と明るい灰は `null`。印象文の組み立ては [palette.md](palette.md)。

## SNS投稿リンク・重複投稿防止 (`/photos/{id}/posts*`)

過去にSNS（X/Instagram/その他）へ投稿した写真と投稿URLを手動で紐づける機能。1枚の写真に
複数の投稿リンクを許容する（再投稿・スレッド分割・複数プラットフォームへの投稿等に対応）。
投稿先は `platform` (`x`|`instagram`|`other`) で区別し、`other` の場合のみ任意の表示名を
`platform_label` に保存できる。X側の画像は切り抜き・透かしでファイルが完全一致しないことが
多いため、重複投稿の警告は xxhash/pHash の完全一致ではなく SigLIP 埋め込みのコサイン類似度で
行う（`GET /photos/{id}/posts/similar`、閾値 `SIMILAR_POST_MIN_SCORE=0.75` は `main.py` 内の
暫定値。実運用で誤検知/見逃しを見ながら調整する前提。プラットフォーム問わず全ての投稿済み写真
が対象）。X公式oEmbedによるキャプション取得（`caption_snippet`）は `platform=x` の投稿のみ
ベストエフォートで実行される。

運用フロー:
1. SNSからダウンロードした投稿済み画像を検索バーにドロップ/貼り付け（既存の `/search/by-image`
   をそのまま流用した逆引き検索）→ 類似候補から該当するローカル写真を選ぶ
2. 写真詳細パネルの「SNS投稿」欄でプラットフォーム（X/Instagram/その他）を選び、投稿URLを
   貼り付けて追加
3. 追加時、類似度の高い「既に投稿済みの写真」があれば `duplicate_warnings` で警告
   （ブロックはしない。最終判断はユーザー）
4. 検索の `posted=true|false` フィルタで「投稿済み/未投稿」を一覧比較できる（プラットフォーム
   問わず、いずれかの投稿リンクがあれば `posted=true` 扱い）

`caption_snippet` は X公式 oEmbed (`https://publish.twitter.com/oembed`) からのベストエフォート
取得（HTMLタグを除去した本文の先頭200文字）。ネットワーク不通や非公開ツイート等で取得できない
場合は `null` のまま登録され、機能はブロックされない。`posted_at` は現状 oEmbed から取得できない
ため常に手動入力（省略可）。`caption_snippet` は `photos_fts.caption` にも集約され、通常の
キーワード検索でツイート本文の一部からも該当写真を引けるようになっている。

## Xデータアーカイブ一括取り込み (`/archive/import*`)

過去のツイート全件を一括で照合・登録するフェーズ2機能。設定画面からXの
「データのアーカイブ」zip（`data/tweets.js` + `data/account.js` + `data/tweets_media/`）を
アップロードすると、`okudana/archive_import.py` がバックグラウンドで:

1. `tweets.js` を解析してツイート一覧（ID・日時・本文・添付画像ファイル名）を抽出
2. `account.js` からアカウント名を取得できればツイートURLを `https://x.com/{handle}/status/{id}`
   の形で構築（取得できない場合も `https://x.com/i/status/{id}` という汎用URL形式で動作する）
3. 既に `photo_posts` にリンク済みのURLは対象から除外（再取り込みしても重複登録しない）
4. `date_from`/`date_to` (YYYY-MM-DD、任意・片側のみでも可) が指定されていれば、
   その期間に投稿されたツイート以外を除外（投稿数が多いと全件の埋め込みに時間が
   かかる ── 実測2,688枚で約16分 ── ため、期間を区切って複数回に分けて取り込む用途)
5. 添付画像を1枚ずつ SigLIP 埋め込みし、ローカル写真ライブラリと類似度照合
   （`ARCHIVE_MATCH_MIN_SCORE=0.75`、`/photos/{id}/posts/similar` と同じ暫定閾値）

**「前回の続きから」(`GET /archive/suggested-date-from`)**: Xのアーカイブ書き出しは
常に全期間のエクスポートで、サーバ側に差分取得の手段がない（申請から取得まで
1日程度かかることもあり、毎回全件を舐めるのは非効率）。そのためアプリ側で
「これまでにリンク済みの投稿のうち最新の投稿日」(`MAX(photo_posts.posted_at)`) を
覚えておき、そこから3日分のバッファを引いた日付を次回の `date_from` の目安として
返す。バッファはレビュー未確定のまま残っていた境界付近の古い候補を取りこぼさない
ための安全マージン。あくまで目安であり、確実に全件拾いたい場合は期間指定なしで
取り込むこと。

**自動では `photo_posts` へ書き込まない。** 閾値を超えた候補は `GET /archive/import-status` の
`candidates[]` としてのみ提示され、ユーザーが設定画面のレビューUIで確認・選択したものだけ
`POST /archive/import/confirm` で確定登録される（誤マッチのリンクを防ぐための必須ステップ）。
確定登録時の `source` は `'archive'`（手動リンクの `'manual'` と区別）。

**実アーカイブで検証済み (2026-07-12)**: ユーザー本人の実際のXデータアーカイブ（約1.7GB、
ツイート10,178件・写真2,688枚）で動作確認した。当初 `data/tweet_media/`（単数形）と
想定していたフォルダ名が実際には `data/tweets_media/`（複数形）だった点のみ実装と相違が
あり修正した。それ以外（`tweets.js` のプレフィックス・`tweet`ラッパー・`id_str`/`created_at`/
`full_text`/`extended_entities.media`のキー名、`account.js`の`account.username`、
`{tweet_id}-{media_basename}`というファイル名規則）はすべて想定通りだった。
実写真とアーカイブ内の実投稿画像（クロップ・透かしあり）とのSigLIP類似度照合も実施し、
意味的類似度による重複投稿検知が機能することを確認した。

## POST /photos/{id}/export

```json
{
  "crop": { "x": 0.1, "y": 0.05, "w": 0.6, "h": 0.6 },      // 省略可（0-1 正規化）
  "watermark": { "text": "© mikan", "position": "bottom-right",
                 "font": "gothic", "opacity": 0.6, "size_pct": 2.5 },   // 省略可（テキスト透かし）
  "strip_metadata": true,   // true = EXIF 全除去 (GPS・機材シリアル含む)。旧名 strip_gps も受理
  "format": "png", "quality": 95, "max_edge": null,         // 既定: PNG・原寸
  "target_mib": null,                                       // 任意。JPEG/WebP のみ
  "frame": { "width": 48, "color": "#ffffff" },             // 省略可。縁。null は縁なし
  "margin": { "width": 80, "color": "#ffffff" },            // 省略可。写真の下、縁の内側。null はなし
  "info": { "fields": ["date", "camera", "iso"], "place": "margin", "font": "gothic" }  // 省略可。撮影情報
}
```

`watermark`はテキスト透かし（`text`必須）と画像透かし（`image_data_url`必須）の**どちらか一方**を指定する。省略または `null` は透かしなし（書き出し画面の「なし」）:

```json
{ "watermark": { "image_data_url": "data:image/png;base64,...", "image_size_pct": 20,
                  "position": "bottom-right", "opacity": 0.8 } }
```

`watermark.position` は 3x3 グリッドの8方向（中央除く）: `top-left`, `top`, `top-right`,
`left`, `right`, `bottom-left`, `bottom`, `bottom-right`。両方式で共通。
`watermark.font` は `GET /export/options` が返す id（既定 `gothic`＝Noto Sans JP）。テキスト方式のみ。
`watermark.size_pct`（テキスト、既定2.5・許容範囲0.5〜20）は書き出し画像の**高さ**に対するフォント
サイズの割合。`watermark.image_size_pct`（画像、既定20・許容範囲1〜100）は書き出し画像の**幅**に
対する透かし画像の幅の割合（アスペクト比は保持）。`image_data_url`はアルファチャンネル付き
PNG/WebP等を`FileReader`でdata URL化したもの（デコード後8MB・4000万px超は500エラーで拒否）。
画像自体のアルファに`opacity`をさらに掛け合わせて合成する。

`format` は `jpeg`|`png`|`webp`（既定は実装上 `jpeg`、UI の既定は PNG）。
`quality` は JPEG/WebP の画質（1–100）。PNG では無視する。
`max_edge` は書き出しファイルの長辺ピクセル。省略または `null` で原寸。指定時は LANCZOS で
その長さになるよう拡大または縮小する（従来は縮小のみだった）。縁や下余白があるときは、
それらを含んだファイルの長辺がその値になる。許容範囲は 1–16384（`export.MAX_EDGE_LIMIT`）。
原寸出力にはこの上限は適用しない。
手順は、切り出し、拡大縮小、透かし、下余白、縁。透かしは写真に載せる。
`frame` は写真の四辺に足す縁。`width` は各辺 1–400。`color` は `#RRGGBB`（省略時は
`#ffffff`。記録するときは小文字）。省略、`null`、幅 0 は縁なし。オブジェクトでない、
幅が整数でない、範囲外、色の形式が違うときは 422。長辺を指定しているときは、縁を含んだ
ファイルの長辺がその値になる。原寸のときは縁の分だけファイルが大きくなる。太さは中の写真の
短辺の半分まで縮む。切り出し記録に残すのは、縮んだあとの太さではなく指定した幅。
`margin` は写真の下、縁の内側に足す余白。`width` は 1–400。色は `#RRGGBB`（省略時は
`#ffffff`）。縁も付くときは、ファイルと記録の余白色を縁の色に合わせる。縁が無い余白は
送られた色のまま（画面では白）。省略、`null`、幅 0 は余白なし。不正な値は `frame` と同じく 422（項目名は
`margin.width` / `margin.color`）。長辺を指定しているときは余白もその長さに含まれる。
原寸のときは余白の分だけファイルが大きくなる。入りきらないときは余白を先に縮め、次に縁を縮める。
切り出しの位置が同じなら、縁と余白と撮影情報が違っても同じ記録とみなす。再書き出しではメモを残して
縁と余白と撮影情報と時刻を更新し、全文索引は動かさない。手動の記録（PUT）はメモを含めて全文索引を更新する。
`info` は写真の下へ載せる撮影情報。`fields` は `date` `camera` `lens` `focal`
`aperture` `shutter` `iso` `software` から選ぶ（重複は除き、この順で保存する）。
`place` は `margin` か `frame` で、記録に残す。省略時は `margin`。余白の幅が 1 以上のときは、
余白と下の縁と、余白の左右の縁を一つの帯にして、その全体に文字を置く。余白が無いときは下の縁に置く。
帯の高さが 16px 未満のときは描かない。
`font` は `gothic` `mincho` `mplus`。省略時は `gothic`。太字面の id は受け付けない。
項目が空、`null`、省略は載せない。未知の項目や場所や書体、`fields` が配列でないときは 422。
文字列はサーバが写真から作り、クライアントの文章は受け取らない。日付は `YYYY.MM.DD`、
カメラはメーカーと機種（機種がメーカーで始まるときは機種だけ）、焦点距離は `85mm`、
絞りは `f/2.8`、シャッターは `1/250` のまま（スラッシュが無いときは `s` を足す）、
ISO は `ISO 400`、編集ソフトは空白を畳んで80字まで。値が無い項目は飛ばす。
描くときは3段で、上段が機種とレンズ（太字）、中段が焦点距離・絞り・シャッター・ISO・
編集ソフト（同じ書体の細い文字）、下段が撮影日（細い文字）。段の中は中黒 ` · `。
空の段は詰め、ファイルの大きさは変えない。帯が無い、または 16px 未満のときは描かない。
上段の文字色は帯の明るさから黒か白を決める。帯の色は、縁があるときは縁、無いときは余白。
中段と下段はその色を帯の色へ寄せて薄くする。
書体は切り出し記録に入れず、画面の設定として残す。透かしは写真の上のままで、この文字とは別。
GPS除去をオンにしても、選んで描いた文字は残る。
`target_mib` は出力ファイルをそのサイズ**以下**に収めるための目安（1 MiB = 1048576 バイト、
0 より大きく 100 以下）。JPEG/WebP のみ。quality を二分探索して、指定バイト数以下で
最も高画質な結果を返す。quality=1 でも超える場合はその結果を返す。PNG では 422。
`target_mib` 指定時は `quality` は使わない。

→ 画像バイナリを `Content-Disposition: attachment` 付きで直接返す（`image/jpeg`|`image/png`|`image/webp`）。
コンテナ内には保存せず、ブラウザへそのままダウンロードさせる。**原本は変更しない。**

## POST /export/external

ライブラリに入っていない画像を、上と同じ書き出し画面で処理する。写真を選んでいない右ペインの「外部画像」
（クリックでファイル選択、またはそのボタンへのドロップ）から開く。検索窓へのドロップは
これまでどおり原本検索で、こちらの書き出しには使わない。

1. `POST /export/external` に multipart の `file` を送る。上限は 256MiB。デコードできないファイルは 422。
2. 応答の `token` で `GET /export/external/{token}/preview` を書き出し画面の下絵にする。
   `width` / `height` は EXIF 向き補正後（RAW は埋め込みプレビュー）のピクセル数。
3. `POST /export/external/{token}` の JSON は `POST /photos/{id}/export` と同じ。
   索引には加えず、`photos.exported_at` も更新しない。
4. 画面を閉じると `DELETE /export/external/{token}`。放置された一時ファイルは 30 分で消える。
   一時ファイルは OS の一時ディレクトリに置き、`data/` には書かない。

## POST /export/dataset

人手タグ付け済み写真を教師/評価データセット用にJSONL+画像zipとして書き出す
（`okudana/dataset_export.py`）。対象は `photo_tags.verified != 0`
（人手が✓確定/✗否認した行のみ、未レビューのタグは対象外）。

```json
{ "include_negatives": true, "include_bird_detail": true }
```

→ `dataset-{timestamp}.zip` を直接返す（`Content-Disposition: attachment`）。中身:

```
dataset.jsonl        # 1行1写真
images/{xxhash}.webp # 1600pxプレビュー (オリジナルではない。GPS/EXIFを含まない)
```

`dataset.jsonl` の1行:

```json
{
  "photo_id": 12345, "xxhash": "a1b2c3d4e5f6a7b8",
  "image_path": "images/a1b2c3d4e5f6a7b8.webp",
  "width": 1600, "height": 1067, "taken_at": "2025-11-03T07:12:44",
  "camera_model": "ILCE-7M4",
  "positive_tags": [{"name": "カワセミ", "kind": "species", "source": "bird", "conf": 0.91}],
  "negative_tags": [{"name": "ヤマセミ", "kind": "species", "source": "bird", "conf": 0.4}],
  "species_detail": [
    {"bbox": "0.42,0.31,0.18,0.22", "yolo_conf": 0.94, "species_ja": "カワセミ",
     "species_sci": "Alcedo atthis", "species_conf": 0.91,
     "topk": [["カワセミ", 0.91], ["ヤマセミ", 0.04]], "verified": 1}
  ]
}
```

対象写真が0件（=1件も✓確定/✗否認したタグが無い）なら404。`negative_tags`は人手が
明示的に却下したAI提案（`verified=-1`）— `MIN_SIM`/`MIN_MARGIN`等の閾値再較正に有用な
ため既定で含める。`species_detail`は`detections`+`bird_ids`を`photo_tags.verified`
（種名タグ名で突き合わせ、`bird_ids.confirmed`は既存UIから更新されない別カラムのため
使わない）でゲートしたもの。

## POST /backup/full

データディレクトリ全体（`okudana.db`は`VACUUM main INTO`で圧縮しながら書き出し、
`vectors.faiss`・`poi.db`（+sidecar）・`species_bank.npz`・`color_bank.npz`・`thumbs/`・
`previews/`はそのままコピー、`backup_manifest.json`同梱）をzipでダウンロード返却する。
`tmp/`（Xアーカイブ取り込みの一時領域）と`backup/`（退避先ディレクトリ自身）は対象外。
スキャン実行中、または別のバックアップ/復元が実行中は409（DB/FAISS/サムネが異なる時点で
混在した「ちぐはぐな」バックアップになるのを避けるため。作成中は内部ロックで
`GET /index/status` の `backup_busy=true` になる）。

## POST /backup/full-restore

multipart/form-data、`file`にバックアップzip（`POST /backup/full`で作成したもの）を指定。
アップロード自体はリクエスト内でチャンク単位にディスクへ書き切るが、実際の検証/退避/展開は
バックグラウンドスレッドに渡し、即座に`{"started": true}`を返す。進捗は
`GET /backup/full-restore-status`をポーリングする。

処理順序: ①受付時に排他ロックを取り `phase=uploading`（この時点からスキャン開始等を拒否）
②zipを検証（`backup_manifest.json` の `format_version`、`okudana.db` または旧 `photofinder.db` の存在、
メンバーが allowlist — DB/オプションファイル/`thumbs|previews` 配下 — のみ、展開先が
`data/` 配下に収まること、絶対パス/シンボリックリンク禁止。失敗時はライブデータに触れない）
③展開に必要な空き容量（非圧縮合計+マージン）を確認
④`data/backup/RESTORE_IN_PROGRESS` マーカーを書き、ライブデータを
`data/backup/before_restore_<timestamp>/`へ**rename**で退避（コピーではないため瞬時。
ステージング自体は追加ディスク不要だが、展開中は旧ツリー+新ツリーが同居するため
ピーク空き容量はおおよそ非圧縮サイズ分が必要。新ステージ完了後に直前世代のみ削除）
⑤zipを`data/`へ展開 ⑥成功したらマーカーを消しプロセスを終了し、Dockerの
`restart: unless-stopped`ポリシーによる再起動を待つ（`vectors.faiss`はプロセス起動時に
一度だけメモリへ読み込まれるため）。⑤が失敗した場合は④の退避を書き戻しマーカーを消し、
プロセスは再起動せずそのまま動作を続ける。途中でプロセスが死んだ場合は次回起動時に
`recover_incomplete_restore` がマーカー/`before_restore_*`を見て自動書き戻しする
（空の `okudana.db` を新規作成しない）。

アップロードサイズ上限は環境変数 `OKUDANA_BACKUP_MAX_UPLOAD_BYTES`（既定 32GiB、
0以下で無制限）。超過時は413。スキャン実行中の409、既にバックアップ/復元実行中なら
`{"started": false, "reason": "backup or restore already running"}`。

## GET /backup/full-restore-status

```json
{ "running": false, "phase": "done", "error": null }
```

`phase`: `idle` | `uploading` | `validating` | `staging` | `extracting` | `done` | `error`。
`done`を確認したフロントは`GET /index/status`を1秒間隔でポーリングし、応答が返るように
なった時点（プロセス再起動完了）で画面をリロードする。

## GET /index/status

```json
{
  "running": true,
  "phase": "extract",                   // scan | extract | flush | idle
  "queue": { "pending": 1240 },
  "total": 1550,                        // 今回スキャン対象の総数 (進捗バーの分母)
  "done_total": 310,
  "eta_seconds": 774.2,                 // 実測レートからの残り推定秒数 (extract フェーズのみ)
  "rate_per_min": 24.8,
  "cancel_requested": false,
  "cancelled": false,                   // 直近スキャンが POST /index/cancel で中断されたか
  "counts": { "added": 45, "updated": 3, "moved": 12, "deleted": 1, "skipped": 98760 },
  "current_root": "/photos/NAS-mirror",
  "errors_recent": [],
  "indexed_total": 99070, "vectors": 99070, "ml_available": true,
  "providers": {
    "siglip_text": null,                // 未ロード (初回使用まで遅延ロード)
    "siglip_vision": "CPUExecutionProvider",
    "yolo": "CPUExecutionProvider"      // CPUイメージでの既定値。CUDAイメージ+
                                         // GPU利用可なら "CUDAExecutionProvider" になる
  },
  "in_docker": true                     // フロントのreveal系UI出し分けに使用
}
```

進捗の受け取りは本エンドポイントのポーリング（UI は 2 秒間隔）。
SSE (`/index/events`) は当初設計にあったが未実装（必要になれば追加）。
停止（`POST /index/cancel`）時、未処理の写真は `index_state='pending'` のまま残るため、
次回スキャン（手動「今すぐスキャン」）で自動的に続きから処理される。

`providers` は各ONNXモデルが実際に使っている実行プロバイダ（`okudana/ml.py`の
`ORT_PROVIDERS = ["CUDAExecutionProvider", "CPUExecutionProvider"]`のうち、実機で
有効だった方）。各モデルは初回使用（検索・スキャン）まで遅延ロードのため、未使用のうちは
`null`。CUDAイメージでもGPUが使えない環境（`nvidia-container-toolkit`未設定等）では
自動的に `CPUExecutionProvider` にフォールバックし、エラーにはならない（設定画面「AI処理」に表示）。
