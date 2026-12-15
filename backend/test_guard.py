"""guard.py の自己チェック. コンテナ内で `python test_guard.py` で実行."""

from datetime import datetime

import guard


def main():
    # 回数制限: 10分に5回、1日に20回
    rl = guard.RateLimiter()
    t = 1_000_000.0
    assert all(rl.allow("a", t + i) for i in range(5))
    assert not rl.allow("a", t + 5), "6回目は拒否"
    assert rl.allow("b", t + 5), "別の IP は影響を受けない"
    for k in range(3):  # 10分ずつ空けて合計20回まで
        assert all(rl.allow("a", t + 700 * (k + 1) + i) for i in range(5))
    assert not rl.allow("a", t + 700 * 4 + 10), "1日20回を超えたら拒否"
    assert rl.allow("a", t + 86400 + 700 * 4), "1日たてば戻る"

    # 人間確認の Cookie: 署名・期限・改ざん
    guard.TURNSTILE_SITEKEY, guard.TURNSTILE_SECRET = "site", "secret"
    c = guard.issue_pass(now=t)
    assert guard.pass_ok(c, now=t + 60)
    assert not guard.pass_ok(c, now=t + guard.PASS_TTL + 1), "期限切れ"
    exp, sig = c.split(".")
    assert not guard.pass_ok(f"{int(exp) + 9999}.{sig}", now=t), "期限の改ざん"
    assert not guard.pass_ok(None, now=t) and not guard.pass_ok("garbage", now=t)
    guard.TURNSTILE_SITEKEY = guard.TURNSTILE_SECRET = ""
    assert guard.pass_ok(None), "Turnstile 未設定なら素通し"

    # 経路: 秘密ヘッダ
    guard.ORIGIN_SECRET = "s3cret"
    assert guard.origin_ok({"x-origin-secret": "s3cret"}) and not guard.origin_ok({})
    assert guard.client_ip({"cf-connecting-ip": "1.2.3.4"}, "9.9.9.9") == "1.2.3.4"
    guard.ORIGIN_SECRET = ""
    assert guard.client_ip({"cf-connecting-ip": "1.2.3.4"}, "9.9.9.9") == "9.9.9.9", "直結時はヘッダを信用しない"

    # コスト上限: 日・月の上限と停止メッセージ
    guard.usage = guard.MemoryUsage()
    guard.DAILY_LIMIT, guard.MONTHLY_LIMIT = 100, 250
    d1 = datetime(2026, 12, 30, 12, tzinfo=guard.JST)
    assert guard.paused_message(d1) is None
    guard.record_egress(100, d1)
    assert "明日" in guard.paused_message(d1)
    d2 = datetime(2026, 12, 31, 12, tzinfo=guard.JST)
    assert guard.paused_message(d2) is None, "日が変われば再開"
    guard.record_egress(150, d2)
    assert "1月1日" in guard.paused_message(d2), guard.paused_message(d2)
    guard.SERVICE_PAUSED = True
    assert "費用" in guard.paused_message(datetime(2027, 1, 5, tzinfo=guard.JST))
    guard.SERVICE_PAUSED = False

    # Firestore（REST）: 偽の HTTP 応答で URL とエラーの扱いを確かめる
    import io
    import json
    from urllib.error import HTTPError

    calls = []

    def fake_urlopen(handlers):
        def urlopen(req, timeout=None):
            calls.append(req.full_url)
            for key, res in handlers.items():
                if key in req.full_url:
                    if isinstance(res, int):
                        raise HTTPError(req.full_url, res, "x", {}, io.BytesIO(b""))
                    return io.BytesIO(json.dumps(res).encode())
            raise AssertionError(f"想定外の URL: {req.full_url}")
        return urlopen

    token = {"access_token": "t", "expires_in": 3600}
    meta = "computeMetadata/v1/instance/service-accounts/default/token"
    fs = guard.FirestoreUsage("p")
    real = guard.urllib.request.urlopen
    try:
        # 記録がまだない月は 0
        guard.urllib.request.urlopen = fake_urlopen({meta: token, "/usage/2026-12": 404})
        assert fs.get("2026-12", "d15") == (0, 0)
        assert any(meta in u for u in calls), "メタデータサーバーの正しい URL でトークンを取る"
        # 記録がある月は値を読む
        guard.urllib.request.urlopen = fake_urlopen({"/usage/2026-12": {"fields": {"total": {"integerValue": "30"}, "d15": {"integerValue": "7"}}}})
        assert fs.get("2026-12", "d15") == (30, 7)
        # 認証の失敗（404 でも）は「記録なし」として飲み込まない
        fs2 = guard.FirestoreUsage("p")
        guard.urllib.request.urlopen = fake_urlopen({"computeMetadata": 404})
        try:
            fs2.get("2026-12", "d15")
            raise AssertionError("認証の失敗が飲み込まれた")
        except HTTPError:
            pass
    finally:
        guard.urllib.request.urlopen = real
    print("OK")


if __name__ == "__main__":
    main()
