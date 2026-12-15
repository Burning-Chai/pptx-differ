import asyncio
import base64
import hashlib
import html
import logging
import os
import re
import tempfile
import traceback
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import guard
from diff.matching import align_slides
from diff.report import generate_report
from diff.structural import extract_structural_diff
from diff.visual import extract_visual_diff

app = FastAPI(title="PPTX Diff Service", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("pptx-diff")

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
FRONTEND = Path(os.getenv("FRONTEND_DIR", "/app/frontend"))
TURNSTILE_ORIGIN = "https://challenges.cloudflare.com"

# LibreOffice は並列実行すると競合するためロックで直列化
_soffice_lock = asyncio.Lock()
_rate = guard.RateLimiter()


# ---------- HTML 応答と CSP ----------


def page(content: str, status: int = 200, allow_turnstile: bool = False) -> HTMLResponse:
    """CSP 付きの HTML 応答. インラインスクリプトはハッシュで許可し、外部スクリプトは読ませない.

    ファイルを扱うページ（トップ・レポート）では外部スクリプトを一切許可しないことで、
    アップロードしたファイルやレポートを第三者のコードが読めないことを保証する.
    """
    hashes = [
        "'sha256-%s'" % base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()
        for s in re.findall(r"<script>(.*?)</script>", content, re.S)
    ]
    script_src = hashes + ([TURNSTILE_ORIGIN] if allow_turnstile else [])
    csp = [
        "default-src 'none'",
        "img-src 'self' data:",
        "style-src 'unsafe-inline'",  # 差分枠の位置指定に style 属性を使う. 外部読み込みは img-src で塞いでいる
        f"script-src {' '.join(script_src) or chr(39) + 'none' + chr(39)}",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
    ]
    if allow_turnstile:
        csp.append(f"frame-src {TURNSTILE_ORIGIN}")
    return HTMLResponse(content, status_code=status, headers={
        "Content-Security-Policy": "; ".join(csp),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    })


_SIMPLE = """<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>PPTX Diff</title>
<style>body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#f0f2f5;color:#333;
display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0}}
.box{{background:#fff;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.1);padding:32px 40px;max-width:520px;text-align:center;line-height:1.7}}
a{{color:#007bff}}</style>{head}</head><body><div class="box">{body}</div></body></html>"""


def simple_page(body: str, status: int = 200, head: str = "", allow_turnstile: bool = False) -> HTMLResponse:
    return page(_SIMPLE.format(body=body, head=head), status, allow_turnstile)


def message_page(title: str, message: str, status: int) -> HTMLResponse:
    return simple_page(
        f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        '<p><a href="/">トップへ戻る</a> ・ <a href="/about">このサービスについて</a></p>', status)


def paused_page(message: str) -> HTMLResponse:
    return simple_page(
        f"<h1>停止中です</h1><p>{html.escape(message)}</p>"
        "<p>このサービスは個人が運営していて、費用に上限を設けています。<br>"
        '急ぎの場合は、<a href="/about#self-host">自分のPCやサーバーで動かす</a>こともできます。</p>'
        '<p><a href="/about">このサービスについて</a></p>', 503)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if request.url.path in ("/health", "/version"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return message_page("エラー", str(exc.detail), exc.status_code)




# ---------- 入口の守り ----------


@app.middleware("http")
async def require_origin(request: Request, call_next):
    if request.url.path != "/health" and not guard.origin_ok(request.headers):
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    return await call_next(request)


def _paused() -> str | None:
    """上限のチェック. チェック自体ができないときは、費用を守るため安全側に倒して止める."""
    try:
        return guard.paused_message()
    except Exception as e:
        log.error("usage check failed: %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
        return "一時的に利用できません。しばらくしてからお試しください。"


def _ip(request: Request) -> str:
    return guard.client_ip(request.headers, request.client.host if request.client else "")


async def _save_upload(upload: UploadFile, dest: Path) -> None:
    """上限を超えた時点で読み込みを打ち切る（巨大ファイルをメモリに載せない）."""
    if not (upload.filename or "").lower().endswith(".pptx"):
        raise HTTPException(400, "pptx ファイルだけに対応しています。")
    size = 0
    with dest.open("wb") as f:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, f"ファイルサイズが上限（{MAX_UPLOAD_MB}MB）を超えています。")
            f.write(chunk)


# ---------- ルート ----------


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/version")
async def version():
    """本番で動いているコードを確認するための情報（デプロイ時に環境変数で渡す）."""
    return {k: os.getenv(v, "") for k, v in
            (("commit", "GIT_COMMIT"), ("image", "IMAGE_DIGEST"), ("revision", "K_REVISION"))}


@app.get("/")
async def index(request: Request):
    if msg := _paused():
        return paused_page(msg)
    if not guard.pass_ok(request.cookies.get(guard.PASS_COOKIE)):
        return RedirectResponse("/verify", 303)
    return page((FRONTEND / "index.html").read_text(encoding="utf-8"))


@app.get("/about")
async def about():
    return page((FRONTEND / "about.html").read_text(encoding="utf-8"))


@app.get("/verify")
async def verify_form():
    """人間確認だけのページ. Turnstile の外部スクリプトはこのページにしか読み込まない."""
    if not guard.turnstile_enabled():
        return RedirectResponse("/", 303)
    return simple_page(
        "<h1>PPTX 差分比較</h1><p>はじめに、ボットでないことを確認します。</p>"
        f'<form method="post" action="/verify"><div class="cf-turnstile" data-sitekey="{html.escape(guard.TURNSTILE_SITEKEY)}"></div>'
        '<p><button type="submit">続ける</button></p></form>'
        '<p><a href="/about">このサービスについて</a></p>',
        head=f'<script src="{TURNSTILE_ORIGIN}/turnstile/v0/api.js" async defer></script>',
        allow_turnstile=True)


@app.post("/verify")
async def verify_submit(request: Request, token: str = Form("", alias="cf-turnstile-response")):
    if not token or not await asyncio.to_thread(guard.verify_turnstile, token, _ip(request)):
        return message_page("確認できませんでした", "もう一度お試しください。", 403)
    res = RedirectResponse("/", 303)
    res.set_cookie(guard.PASS_COOKIE, guard.issue_pass(), max_age=guard.PASS_TTL,
                   httponly=True, secure=True, samesite="strict")
    return res


@app.post("/diff")
async def diff(
    request: Request,
    old_file: UploadFile = File(...),
    new_file: UploadFile = File(...),
    all: bool = Query(False, description="全スライドを表示する場合 true"),
    all_form: bool = Form(False, alias="all"),
):
    if msg := _paused():
        return paused_page(msg)
    if not guard.pass_ok(request.cookies.get(guard.PASS_COOKIE)):
        return simple_page('<h1>確認の有効期限が切れました</h1><p><a href="/verify">もう一度確認する</a></p>', 403)
    if not _rate.allow(_ip(request)):
        return message_page("回数の上限です", "短時間に多く使われたため、少し時間をおいてからお試しください（10分に5回、1日に20回まで）。", 429)

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            old_path, new_path = tmp / "old.pptx", tmp / "new.pptx"
            await _save_upload(old_file, old_path)
            await _save_upload(new_file, new_path)

            alignments = align_slides(old_path, new_path)
            structural = extract_structural_diff(old_path, new_path, alignments)
            async with _soffice_lock:
                visual = await asyncio.to_thread(extract_visual_diff, old_path, new_path, tmp, alignments)
            report = generate_report(structural, visual, alignments, show_all=all or all_form)
    except HTTPException:
        raise
    except Exception as e:
        # 例外メッセージにはファイルの内容が含まれうるので、ログにも応答にも出さない（型とスタックだけ）.
        # ここで握りつぶすのは、外に投げるとサーバー（Hypercorn）がメッセージ付きでログに出すため
        log.error("diff failed: %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
        return message_page("エラー", "処理に失敗しました。ファイルが壊れていないか確認してください。", 500)

    try:
        guard.record_egress(len(report.encode()))
    except Exception as e:
        # 記録に失敗しても、作ったレポートは返す（次のリクエストの上限チェックで止まる）
        log.error("usage record failed: %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
    return page(report)
