"""予算超過で Cloud Run を「停止中」にし、毎月1日に戻す Cloud Run functions.

Pub/Sub トピック budget-alerts に届くメッセージで動く:
- Cloud Billing の予算通知: costAmount >= budgetAmount なら SERVICE_PAUSED=true
- Cloud Scheduler からの {"resume": true}: SERVICE_PAUSED=false
アプリは SERVICE_PAUSED=true のとき、すべてのページで「停止中」を表示する.
課金アカウントを切り離す方法は「停止中」ページも出せなくなるので使わない.
"""

import base64
import json
import os

import functions_framework
from google.cloud import run_v2


def desired_state(msg: dict) -> bool | None:
    if msg.get("resume"):
        return False
    if "costAmount" in msg and "budgetAmount" in msg:
        return msg["costAmount"] >= msg["budgetAmount"] or None  # 未達なら何もしない
    return None


@functions_framework.cloud_event
def handle(event):
    msg = json.loads(base64.b64decode(event.data["message"]["data"]))
    if "costAmount" in msg:  # 今月の使用額の確認用（関数のログにだけ出る）
        print(f"今月の使用額 {msg['costAmount']} / 予算 {msg.get('budgetAmount')} {msg.get('currencyCode', '')}")
    paused = desired_state(msg)
    if paused is None:
        return
    value = "true" if paused else "false"

    client = run_v2.ServicesClient()
    # SERVICE_NAME = projects/<PROJECT>/locations/<REGION>/services/<SERVICE>
    svc = client.get_service(name=os.environ["SERVICE_NAME"])
    env = svc.template.containers[0].env
    current = next((e for e in env if e.name == "SERVICE_PAUSED"), None)
    if current and current.value == value:
        return  # 予算通知は1日に何度も届くので、同じ状態なら何もしない
    if current:
        current.value = value
    else:
        env.append(run_v2.EnvVar(name="SERVICE_PAUSED", value=value))
    client.update_service(service=svc).result()
    print(f"SERVICE_PAUSED={value}")


if __name__ == "__main__":  # 判定ロジックの自己チェック
    assert desired_state({"costAmount": 510, "budgetAmount": 500}) is True
    assert desired_state({"costAmount": 120, "budgetAmount": 500}) is None
    assert desired_state({"resume": True}) is False
    assert desired_state({}) is None
    print("OK")
