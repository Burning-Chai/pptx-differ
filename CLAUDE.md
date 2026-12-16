# PPTX Diff Service — CLAUDE.md

## プロジェクト概要

PowerPointファイル2つを受け取り、テキスト差分・フォント差分・ビジュアル差分をHTMLレポートとして返すWebサービス。個人運営の無料公開サービス（Cloud Run + Cloudflare）として運用する前提で、「アップロードされたデータを保存しない」約束を最優先にしている。ライセンスは AGPL-3.0。

---

## ディレクトリ構成

```
pptx-diff/
├── CLAUDE.md
├── docker-compose.yml
├── Dockerfile
├── .env.example
├── backend/
│   ├── main.py              # FastAPI エントリポイント（ルーティング・CSP・エラー処理）
│   ├── guard.py             # 公開運用の守り（秘密ヘッダ・Turnstile・回数制限・コスト上限）
│   ├── diff/
│   │   ├── __init__.py
│   │   ├── matching.py      # スライド照合（類似度 + 順序保存DP）
│   │   ├── structural.py    # python-pptx によるテキスト・フォント差分
│   │   ├── visual.py        # LibreOffice + Pillow による画像差分
│   │   └── report.py        # HTMLレポート生成
│   ├── test_diff.py         # 差分ロジックの自己チェック
│   ├── test_guard.py        # guard.py の自己チェック
│   └── requirements.txt
├── .github/workflows/
│   ├── deploy.yml           # main への push で Cloud Run にデプロイ（Workload Identity Federation）
│   └── snapshot.yml         # 本番構成のスナップショットを毎日公開ログに出す
├── cloudflare/              # pptx-differ.yanou.uk → Cloud Run の中継 Worker
├── ops/budget-guard/        # 予算超過で SERVICE_PAUSED=true にする Cloud Run functions
├── docs/deploy.md           # デプロイ手順（docs/deploy-plan.md は非公開の計画メモで git 管理外）
└── frontend/
    ├── index.html           # アップロードUI（普通のフォーム送信）
    └── about.html           # このサービスについて（個人運営・上限・プライバシー・セルフホスト）
```

---

## 技術スタック

| レイヤー | 技術 |
|----------|------|
| API | FastAPI (Python 3.12) + Hypercorn（h2c 対応。Cloud Run のエンドツーエンド HTTP/2 用） |
| PPTX解析 | python-pptx |
| スライド画像変換 | LibreOffice headless + pdftoppm |
| 画像差分 | Pillow |
| フロントエンド | 静的HTML（バニラJS）— FastAPIから配信 |
| コンテナ | Docker + docker-compose |

---

## API仕様

### `POST /diff`

**リクエスト:** `multipart/form-data`

| フィールド | 型 | 説明 |
|------------|----|------|
| `old_file` | file | 旧バージョンの .pptx |
| `new_file` | file | 新バージョンの .pptx |
| `all` | クエリ or フォーム | `true` で全スライド表示 |

**レスポンス:** `text/html` — HTMLレポート（CSP 付き）をストリーミングで返す。処理中は10秒ごとに経過時間を送り（途中の経路のタイムアウト対策）、完了したら処理中の表示を隠してレポートを続けて送る。事前チェックのエラーは HTML ページで返す

**エラー:**
- `400` — pptxでないファイル
- `403` — 人間確認（Turnstile）の Cookie がない・期限切れ
- `413` — ファイルサイズ超過
- `429` — IP ごとの回数制限（10分に5回、1日に20回）
- `500` — 変換失敗（例外メッセージはファイルの内容を含みうるので、応答にもログにも出さない）
- `503` — 停止中（通信量の上限、または `SERVICE_PAUSED=true`）、または混雑（比較を同時に2件処理中）

### `GET /health`

ヘルスチェック。`{"status": "ok"}` を返す。

### `GET /version`

`{"commit", "image", "revision"}` を返す（環境変数 `GIT_COMMIT` / `IMAGE_DIGEST` / `K_REVISION`）。

### `GET /`

`frontend/index.html` を返す。停止中なら停止ページ、人間確認が未済なら `/verify` へリダイレクト。

### `GET /about`

`frontend/about.html` を返す。

### `GET /verify` / `POST /verify`

Turnstile による人間確認。成功すると署名付きの Cookie（30分）を発行する。Turnstile の外部スクリプトはこのページだけで読み込む。

### セキュリティの約束（変更するときは要注意）

- **ファイルを扱うページ（`/` とレポート）では外部スクリプトを一切読み込まない**。CSP はインラインスクリプトの SHA-256 ハッシュで許可している（`main.page()`）。インラインのイベントハンドラ（`onclick` など）は使えない
- 広告・解析ツールは入れない
- アップロードされたファイルやレポートは保存しない。保存するのは送信バイト数の合計値だけ（Firestore）
- `ORIGIN_SECRET` 設定時は `x-origin-secret` ヘッダのないリクエストを拒否する（Cloudflare Workers 経由を強制）

---

## 差分処理の仕様

### テキスト・フォント差分 (`structural.py`)

- スライド照合（`matching.py`）：テキスト類似度 + 画像ハッシュの類似度行列を作り、順序を保存するDP（重み付きLCS）で対応付け。類似度0.8以上の削除+追加の組は「移動」
- slide_id：ID一致ペアの内容が平均0.5以上似ていれば「同じファイルから派生」とみなし、ID一致を類似度0.9に引き上げ（全面書き換えでも追える）。無関係なファイルはIDが偶然一致するため使わない
- shape照合：id+種類（テキストが明らかに別物なら保留）→ 画像ハッシュ → テキスト類似度 → id+種類 → 名前+種類 の順。グループは展開、表セル・グラフ系列値・スピーカーノートも比較
- shapeの追加・削除・画像差し替え・位置/サイズ変更（1pt超）を検出
- 段落列を SequenceMatcher でアライメントしてから、段落内は文字単位で差分
- フォント属性（name / size / bold / italic / color）は1文字単位で比較（run分割による誤検出なし）
- スライド番号・日付の自動フィールド（`<a:fld type="slidenum">`、`type="datetime…"`）は値ではなく固定の記号で比べる（スライドの増減や開いた日で値が変わるため）。手打ちの番号は区別できない
- 非表示スライドも比較対象。バッジで示し、表示/非表示の切り替えは変更として扱う

### ビジュアル差分 (`visual.py`)

1. LibreOffice headless で .pptx → PDF 変換（`ExportHiddenSlides` で非表示スライドも出力。省くと python-pptx のスライド番号と画像の番号がずれる）
2. pdftoppm で PDF → PNG（100 dpi）
3. Pillow で2画像のピクセル差分を取得。スライド番号・日付の自動フィールドを含む図形の範囲は、旧・新の両方で白く塗ってから比べる（LibreOffice は番号を実際の位置で、日付を変換した日で描き直すため）
4. 閾値15以上（RGB各チャネルの最大差）の変化ピクセルをdilate → 8pxグリッドで近接ごとに連結成分化 → 領域ごとにBounding Box
5. 各枠の横幅で画像全高の画素行を SequenceMatcher でアライメントし、上下にずれただけの行を除外（段落挿入で下がずれても挿入行だけが枠に残る）。SSIMは検証の結果、LibreOfficeの描画が決定的でノイズ除去の効果がなく、ずれにも効かないため不採用
6. 残った枠ごとに、旧画像を上下左右 ±2px ずらしてぼかし（半径1.5）、どれかのずらし方で差が枠内コントラストの25%未満になれば「ずれただけ」として除外（図形を 0.2pt 動かしただけで、小数 px のずれにより枠全体が赤くなるのを防ぐ。句点1つの追加は約43%で残る）。1pt 超の移動は構造差分の位置変更として出る
7. 差分領域を % 座標で返し、ブラウザ側で新画像の上に CSS で赤枠を重ねる
8. 画像は WebP（品質80）の Base64 で埋め込む（転送量＝費用を抑えるため）

### HTMLレポート仕様

- 変更ありスライドのみデフォルト表示（`?all=true` で全表示）
- 各スライドカード：旧画像 / 新画像（赤枠を重ねる）の2カラム
- ブリンクボタンで旧↔新をCSS animationで切り替え（旧の列の画像を使い回し、同じ画像を2回埋め込まない）
- テキスト変更：打ち消し線（赤）→ 新テキスト（緑）
- フォント変更：変更フィールド名と旧→新の値

---

## 開発・起動手順

### 初回セットアップ

```bash
git clone <repo>
cd pptx-diff
cp .env.example .env
docker compose build
```

### 起動

```bash
docker compose up
```

ブラウザで http://localhost:19481 を開く。

### ホットリロード

`backend/` の変更は Hypercorn の `--reload`（docker-compose の `HYPERCORN_FLAGS`）により自動反映。
`frontend/index.html` の変更もボリュームマウントで即反映。

### テスト用コマンド

```bash
# 自己チェック
docker exec -w /app/backend pptx-differ-app-1 sh -c "python test_diff.py && python test_guard.py"

# ヘルスチェック
curl http://localhost:19481/health

# CLIでdiff実行（レスポンスをHTMLファイルに保存）
curl -X POST http://localhost:19481/diff \
  -F "old_file=@old.pptx" \
  -F "new_file=@new.pptx" \
  -o report.html

# 全スライド表示
curl -X POST "http://localhost:19481/diff?all=true" \
  -F "old_file=@old.pptx" \
  -F "new_file=@new.pptx" \
  -o report.html
```

---

## Dockerの構成メモ

- LibreOfficeのheadless起動は `/tmp` への書き込みが必要
- LibreOfficeは並列実行すると競合するため、**変換は1つずつ**（asyncio.Lock使用）。Cloud Run は最大1台・同時4リクエストで、比較は同時2件まで（処理中1件＋順番待ち1件）。重い比較の最中でもトップページなどは開ける
- 途中で切断されても、裏の変換が終わるまでロックを持ち、その後に一時ファイルを消す（スレッドは止められないため）
- タイムアウト：Cloud Run 600秒、LibreOffice 変換は1ファイル240秒（`SOFFICE_TIMEOUT`）。本番の1vCPUでは手元の約2.7倍かかる（400枚で約4分半）
- 一時ファイルは `tempfile.TemporaryDirectory()` で作成し、レスポンス後に自動削除
- コンテナ内ユーザーは非root（`appuser`）で動作

---

## 環境変数

`.env.example` を参照。公開運用向けの変数（`ORIGIN_SECRET`、`TURNSTILE_*`、`COOKIE_KEY`、`DAILY_LIMIT_MB`、`MONTHLY_LIMIT_GB`、`FIRESTORE_PROJECT`、`SERVICE_PAUSED`、`GIT_COMMIT`、`IMAGE_DIGEST`）は、未設定なら無効になり、ローカル開発では空のままでよい。

---

## よくある問題

**LibreOfficeが見つからないエラー**
→ Dockerコンテナ内で実行しているか確認。ローカル直実行は非推奨。

**変換が遅い（10秒以上）**
→ 初回はLibreOfficeの起動コストがある。2回目以降は速い。
→ SLIDE_DPIを下げると高速化（100dpi程度でも差分確認には十分）。

**大きいPPTXでメモリエラー**
→ docker-compose.yml の `mem_limit` を引き上げる（デフォルト: 2g）。
