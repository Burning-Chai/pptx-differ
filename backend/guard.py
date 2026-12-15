"""公開運用のための守り: 経路の確認・人間確認・回数制限・コスト上限.

どれも環境変数が未設定なら無効になり、ローカル開発ではそのまま動く.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timedelta
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")

# Cloudflare Workers が付ける秘密ヘッダ. 設定時はこれがないリクエストを拒否する（run.app 直叩き対策）
ORIGIN_SECRET = os.getenv("ORIGIN_SECRET", "")
TURNSTILE_SITEKEY = os.getenv("TURNSTILE_SITEKEY", "")
TURNSTILE_SECRET = os.getenv("TURNSTILE_SECRET", "")
# 人間確認済み Cookie の署名鍵. 未設定ならプロセスごとに生成（再起動で再確認になるだけ）
COOKIE_KEY = os.getenv("COOKIE_KEY", "").encode() or secrets.token_bytes(32)
PASS_COOKIE = "pass"
PASS_TTL = 30 * 60

DAILY_LIMIT = int(float(os.getenv("DAILY_LIMIT_MB", "700")) * 1024**2)
MONTHLY_LIMIT = int(float(os.getenv("MONTHLY_LIMIT_GB", "20")) * 1024**3)
SERVICE_PAUSED = os.getenv("SERVICE_PAUSED", "").lower() == "true"  # 予算超過時に外部から立てる
FIRESTORE_PROJECT = os.getenv("FIRESTORE_PROJECT", "")

RATE_LIMITS = ((5, 600), (20, 86400))  # (回数, 秒): 10分に5回、1日に20回


# ---------- 経路と IP ----------


def origin_ok(headers) -> bool:
    return not ORIGIN_SECRET or hmac.compare_digest(headers.get("x-origin-secret", ""), ORIGIN_SECRET)


def client_ip(headers, fallback: str) -> str:
    # 秘密ヘッダで Cloudflare 経由が保証されているときだけ CF-Connecting-IP を信用する
    return headers.get("cf-connecting-ip", fallback) if ORIGIN_SECRET else fallback


# ---------- 人間確認 (Turnstile) ----------


def turnstile_enabled() -> bool:
    return bool(TURNSTILE_SITEKEY and TURNSTILE_SECRET)


def verify_turnstile(token: str, ip: str) -> bool:
    data = urllib.parse.urlencode({"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip}).encode()
    req = urllib.request.Request("https://challenges.cloudflare.com/turnstile/v0/siteverify", data=data)
    with urllib.request.urlopen(req, timeout=10) as res:
        return bool(json.load(res).get("success"))


def _sign(msg: str) -> str:
    return base64.urlsafe_b64encode(hmac.new(COOKIE_KEY, msg.encode(), hashlib.sha256).digest()).decode().rstrip("=")


def issue_pass(now: float | None = None) -> str:
    exp = str(int((now or time.time()) + PASS_TTL))
    return f"{exp}.{_sign(exp)}"


def pass_ok(cookie: str | None, now: float | None = None) -> bool:
    if not turnstile_enabled():
        return True
    exp, _, sig = (cookie or "").partition(".")
    return exp.isdigit() and int(exp) > (now or time.time()) and hmac.compare_digest(sig, _sign(exp))


# ---------- IP ごとの回数制限 ----------


class RateLimiter:
    # ponytail: メモリ上の dict. 最大インスタンス数1が前提. 複数台にするなら共有ストアへ
    def __init__(self, limits=RATE_LIMITS):
        self.limits = limits
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, ip: str, now: float | None = None) -> bool:
        now = now or time.time()
        window = max(sec for _, sec in self.limits)
        for key in [k for k, q in self.hits.items() if not q or q[-1] < now - window]:
            del self.hits[key]  # 古い IP を掃除
        q = self.hits[ip]
        while q and q[0] < now - window:
            q.popleft()
        if any(sum(t >= now - sec for t in q) >= n for n, sec in self.limits):
            return False
        q.append(now)
        return True


# ---------- コスト上限（外向き通信量） ----------


class MemoryUsage:
    def __init__(self):
        self.data: dict[str, int] = defaultdict(int)

    def get(self, month: str, day: str) -> tuple[int, int]:
        return self.data[f"{month}/total"], self.data[f"{month}/{day}"]

    def add(self, month: str, day: str, n: int) -> None:
        self.data[f"{month}/total"] += n
        self.data[f"{month}/{day}"] += n


class FirestoreUsage:
    """Firestore REST API で月ごとの送信バイト数を保存する. 保存するのは合計値だけ.

    ドキュメント usage/{YYYY-MM} = {total: int, d01: int, ..., d31: int}
    """

    def __init__(self, project: str):
        self.doc_root = f"projects/{project}/databases/(default)/documents"
        self.url = f"https://firestore.googleapis.com/v1/{self.doc_root}"
        self._token, self._token_exp = "", 0.0

    def _auth(self) -> str:
        if time.time() > self._token_exp - 60:  # Cloud Run のメタデータサーバーから取得
            req = urllib.request.Request(
                "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
                headers={"Metadata-Flavor": "Google"})
            with urllib.request.urlopen(req, timeout=5) as res:
                tok = json.load(res)
            self._token, self._token_exp = tok["access_token"], time.time() + tok["expires_in"]
        return self._token

    def _call(self, url: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": f"Bearer {self._auth()}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.load(res)

    def get(self, month: str, day: str) -> tuple[int, int]:
        self._auth()  # 認証の失敗は外へ投げる（下の「記録なし＝404」と混同しない）
        try:
            fields = self._call(f"{self.url}/usage/{month}").get("fields", {})
        except HTTPError as e:
            if e.code == 404:
                return 0, 0
            raise
        val = lambda k: int(fields.get(k, {}).get("integerValue", 0))
        return val("total"), val(day)

    def add(self, month: str, day: str, n: int) -> None:
        inc = {"integerValue": str(n)}
        self._call(f"{self.url}:commit", {"writes": [{
            "update": {"name": f"{self.doc_root}/usage/{month}", "fields": {}},
            "updateMask": {"fieldPaths": []},  # 既存フィールドは変えずに upsert
            "updateTransforms": [{"fieldPath": "total", "increment": inc}, {"fieldPath": day, "increment": inc}],
        }]})


usage = FirestoreUsage(FIRESTORE_PROJECT) if FIRESTORE_PROJECT else MemoryUsage()


def _keys(now: datetime) -> tuple[str, str]:
    return now.strftime("%Y-%m"), now.strftime("d%d")


def paused_message(now: datetime | None = None) -> str | None:
    """停止中なら利用者向けの説明を返す. 動いているなら None."""
    now = now or datetime.now(JST)
    next_month = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
    if SERVICE_PAUSED:
        return f"今月の費用の上限に達したため、停止しています。{next_month:%-m月%-d日}に再開します。"
    month_total, day_total = usage.get(*_keys(now))
    if month_total >= MONTHLY_LIMIT:
        return f"今月の利用量の上限に達したため、停止しています。{next_month:%-m月%-d日}に再開します。"
    if day_total >= DAILY_LIMIT:
        return "今日の利用量の上限に達したため、停止しています。明日（日本時間 0:00）に再開します。"
    return None


def record_egress(n: int, now: datetime | None = None) -> None:
    usage.add(*_keys(now or datetime.now(JST)), n)
