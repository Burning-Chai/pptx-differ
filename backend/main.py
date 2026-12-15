import asyncio
import base64
import hashlib
import html
import logging
import os
import re
import tempfile
import time
import traceback
from pathlib import Path

import anyio
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

import guard
from diff.matching import align_slides
from diff.report import REPORT_TAIL, report_body, report_head
from diff.structural import extract_structural_diff
from diff.visual import extract_visual_diff

app = FastAPI(title="PPTX Diff Service", docs_url=None, redoc_url=None, openapi_url=None)
log = logging.getLogger("pptx-diff")

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
FRONTEND = Path(os.getenv("FRONTEND_DIR", "/app/frontend"))
TURNSTILE_ORIGIN = "https://challenges.cloudflare.com"
MAX_ACTIVE_DIFFS = 2  # 同時に受け付ける比較（処理中1件 + 順番待ち1件）. メモリを守るため
HEARTBEAT_SEC = 10  # 処理中、この間隔で経過時間を送り、途中の経路に「応答がない」と判断させない

# LibreOffice は並列実行すると競合するためロックで直列化
_soffice_lock = asyncio.Lock()
_active_diffs = 0  # 送信中の比較の数（最大インスタンス数1が前提）
_rate = guard.RateLimiter()


# ---------- HTML 応答と CSP ----------


def security_headers(content: str, allow_turnstile: bool = False) -> dict[str, str]:
    """CSP などのヘッダ. インラインスクリプトはハッシュで許可し、外部スクリプトは読ませない.

    ファイルを扱うページ（トップ・レポート）では外部スクリプトを一切許可しないことで、
    アップロードしたファイルやレポートを第三者のコードが読めないことを保証する.
    content にはそのページで使うインラインスクリプトがすべて含まれている必要がある.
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
    return {
        "Content-Security-Policy": "; ".join(csp),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }


def page(content: str, status: int = 200, allow_turnstile: bool = False) -> HTMLResponse:
    return HTMLResponse(content, status_code=status, headers=security_headers(content, allow_turnstile))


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


def _display_name(upload: UploadFile) -> str:
    """レポートに表示するファイル名. パスと制御文字を除き、長すぎれば切る（保存・ログには使わない）."""
    name = (upload.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable())
    return name if len(name) <= 120 else name[:117] + "…"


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
    if _active_diffs >= MAX_ACTIVE_DIFFS:
        return message_page("混雑しています", "ほかの方の比較を処理中です。少し時間をおいてからお試しください。", 503)
    if not _rate.allow(_ip(request)):
        return message_page("回数の上限です", "短時間に多く使われたため、少し時間をおいてからお試しください（10分に5回、1日に20回まで）。", 429)

    tmpdir = tempfile.TemporaryDirectory()  # 途中で切断されても、ここか finalizer で必ず消える
    try:
        tmp = Path(tmpdir.name)
        old_path, new_path = tmp / "old.pptx", tmp / "new.pptx"
        await _save_upload(old_file, old_path)
        await _save_upload(new_file, new_path)
    except BaseException:
        tmpdir.cleanup()
        raise

    show_all = all or all_form
    names = (_display_name(old_file), _display_name(new_file))
    headers = security_headers(REPORT_TAIL)
    return StreamingResponse(_stream_report(tmpdir, old_path, new_path, show_all, names), media_type="text/html; charset=utf-8", headers=headers)


async def _wait(task: asyncio.Task, started: float):
    """task が終わるまで、HEARTBEAT_SEC ごとに経過時間の行を返す."""
    while not (await asyncio.wait({task}, timeout=HEARTBEAT_SEC))[0]:
        yield f'<p class="tick">処理中…（{int(time.monotonic() - started)}秒経過）</p>\n'


async def _settle(task: asyncio.Task) -> None:
    """切断されても task（スレッドは止められない）が終わるまで待つ.
    例外は回収して型だけ記録する（放置すると asyncio がメッセージ付きでログに出す）."""
    with anyio.CancelScope(shield=True):
        await asyncio.wait({task})
    if not task.cancelled() and (e := task.exception()):
        log.error("background task failed after disconnect: %s", type(e).__name__)


def _structural(old_path: Path, new_path: Path):
    alignments = align_slides(old_path, new_path)
    return alignments, extract_structural_diff(old_path, new_path, alignments)


async def _stream_report(tmpdir, old_path: Path, new_path: Path, show_all: bool, names: tuple[str, str]):
    """進み具合を少しずつ送り、最後にレポートを送る. サーバーには何も残さない."""
    global _active_diffs
    _active_diffs += 1  # 送信が始まってから数える（始まらなかった応答で数がずれないように）
    started, sent = time.monotonic(), 0
    task: asyncio.Task | None = None

    def out(html_text: str) -> bytes:
        nonlocal sent
        data = html_text.encode()
        sent += len(data)
        return data

    try:
        yield out(report_head(*names) + '<div id="progress"><p>ファイルを受け取りました。スライドの対応を調べています…</p>\n')
        task = asyncio.create_task(asyncio.to_thread(_structural, old_path, new_path))
        async for tick in _wait(task, started):
            yield out(tick)
        alignments, structural = task.result()

        # LibreOffice は1つずつ. 使用中なら順番待ちの間も経過時間を送り続ける
        if _soffice_lock.locked():
            yield out("<p>ほかの方の比較が終わるのを待っています…</p>\n")
        acquiring = asyncio.create_task(_soffice_lock.acquire())
        try:
            async for tick in _wait(acquiring, started):
                yield out(tick)
        except BaseException:
            acquiring.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.wait({acquiring})
            if not acquiring.cancelled():  # 取り消しが間に合わず取れていたら返す
                _soffice_lock.release()
            raise
        try:
            yield out("<p>スライドを画像に変換して比べています…（大きなファイルでは数分かかります）</p>\n")
            task = asyncio.create_task(asyncio.to_thread(extract_visual_diff, old_path, new_path, Path(tmpdir.name), alignments))
            try:
                async for tick in _wait(task, started):
                    yield out(tick)
            except BaseException:
                # 途中で切断されても、裏の変換が終わるまでロックを持つ.
                # 先に外すと次のリクエストの LibreOffice と同時に動いて競合する
                await _settle(task)
                raise
            visual = task.result()
        finally:
            _soffice_lock.release()

        yield out('</div><style>#progress{display:none}</style>\n' + report_body(structural, visual, alignments, show_all, *names))
    except Exception as e:
        # 例外メッセージにはファイルの内容が含まれうるので、ログにも応答にも出さない（型とスタックだけ）
        log.error("diff failed: %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
        yield out('<p class="error">処理に失敗しました。ファイルが壊れていないか確認してください。</p></div>' + REPORT_TAIL)
    finally:
        _active_diffs -= 1
        if task and not task.done():  # 構造差分の途中で切断された場合も、終わってから消す
            await _settle(task)
        tmpdir.cleanup()
        try:
            guard.record_egress(sent)
        except Exception as e:
            # 記録に失敗しても利用者への応答には影響させない（次のリクエストの上限チェックで止まる）
            log.error("usage record failed: %s\n%s", type(e).__name__, "".join(traceback.format_tb(e.__traceback__)))
