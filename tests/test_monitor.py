import json
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.feishu import report, task_text
from app.main import create_app
from app.monitor import Monitor
from app.monitor_store import CST, Store, now

DT = datetime(2026, 12, 12, 8, tzinfo=CST)
ENV = dict(WORKBUDDY_BASE_URL="http://panel", WORKBUDDY_PANEL_TOKEN="panel-token",
           GATEWAY_ADMIN_TOKEN="admin", FEISHU_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/test",
           FEISHU_WEBHOOK_SECRET="secret")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setattr("app.monitor.time.sleep", lambda _: None)
    calls, cards = [], []
    panel = dict(accounts=[dict(uid="local", realm="cn")], balance=900, signed=True,
                 tasks=[dict(task_code="Model_chat_GLM5.2", target=1, current=0, credit=100),
                        dict(task_code="achieved", claimable=True, credit=10),
                        dict(task_code="first_buddy", title="领养", description="请确认协议", credit=300),
                        dict(task_code="hidden", locked=True), dict(task_code="done", claimed=True)])

    def serve(req):
        path = req.url.path
        calls.append(path)
        if req.url.host == "open.feishu.cn":
            assert "authorization" not in req.headers
            data = json.loads(req.content)
            assert data["sign"]
            cards.append(data)
            return httpx.Response(200, json={"code": 0})
        if req.url.host == "panel":
            assert req.headers["authorization"] == "Bearer panel-token"
        else:
            assert req.headers["authorization"] == "Bearer admin"
        if path.endswith("/balance") and panel["balance"] is None:
            return httpx.Response(502)
        if path.endswith(("/claim", "/auto")):
            assert json.loads(req.content)["task_code"] in {"Model_chat_GLM5.2", "achieved"}
        if path.endswith("/accept"):
            assert json.loads(req.content) == {"task_codes": ["Library_read"]}
            panel["tasks"][0]["accept_status"] = "accepted"
        result = {
            "/admin/capacity": {"channels": {"listingo_shengsuanyun": {
                "health": "healthy", "last_hour": {"executions": 7},
                "budget": {"known": True, "spent_cny": 1.234, "reserved_cny": 0, "remaining_cny": 8.766},
            }}},
            "/status": {"workbuddy": {"state": "closed"}}, "/admin/workbuddy/probe": {},
            "/panel/api/overview": {"accounts": panel["accounts"]},
            "/panel/api/accounts/local/tasks": {"tasks": panel["tasks"]},
            "/panel/api/accounts/local/tasks/accept": {"ok": True},
            "/panel/api/accounts/local/checkin": {"checkin_done": panel["signed"]},
            "/panel/api/accounts/local/balance": {"credits": panel["balance"]},
            "/panel/api/credit_log": {"total": 160, "by_source": [{"key": "checkin", "credit": 50},
                                                                  {"key": "task", "credit": 110}]},
            "/panel/api/accounts/local/tasks/auto": {"ok": True, "claimed": True, "credit": 100},
            "/panel/api/accounts/local/tasks/claim": {"ok": True, "credit": 10},
        }
        return httpx.Response(200, json=result[path])

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        yield Monitor(Store(tmp_path / "monitor.db"), client, ENV), panel, cards, calls


def test_ssy_report(worker):
    m, _, cards, calls = worker
    m.env = dict(m.env, LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED="true")
    m.store.record("gateway", "ok", "shengsuanyun", DT.date().isoformat())
    m.tick(DT)
    content = json.dumps(cards, ensure_ascii=False)
    assert "/admin/capacity" in calls
    assert "胜算云兜底 1 次" in content and "方舟兜底 0 次" in content
    assert "近一小时执行 7 次" in content and "¥1.2340" in content


def test_tasks_and_schedule(worker):
    m, _, cards, calls = worker
    m.tick(DT - timedelta(minutes=30))
    assert not cards
    m.tick(DT)
    Monitor(m.store, m.client, ENV).tick(DT)
    m.tick(DT + timedelta(hours=6))
    m.tick(DT + timedelta(hours=12))
    assert len(cards) == 3
    assert calls.count("/admin/workbuddy/probe") == 3
    for tail in ("/checkin", "/auto", "/claim"):
        assert sum(path.endswith(tail) for path in calls) == 1
    content = json.dumps(cards[0], ensure_ascii=False)
    for text in ("请确认协议", "奖励 300 积分", "+100 积分", "+10 积分", "已签到（+50 积分）"):
        assert text in content
    for text in ("markdown", "lark_md", "hidden", "panel-token"):
        assert text not in content
    m.tick(DT + timedelta(days=1))
    assert len(cards) == 4


def test_migrated_claims_include_other_income_without_double_counting(worker, monkeypatch):
    m, _, _, _ = worker
    api = m.api

    def partial(path, *args, **kwargs):
        if path == "/credit_log":
            return {"total": 150, "by_source": [{"key": "checkin", "credit": 100},
                                                {"key": "task", "credit": 50}]}
        return api(path, *args, **kwargs)

    monkeypatch.setattr(m, "api", partial)
    assert m.inspect(DT, True)["income"] == "至少 210 积分（含领奖回执）"


def test_utc_panel_yesterday_flag_does_not_skip_morning(worker):
    m, panel, _, calls = worker
    panel["accounts"][0]["checkin_done"] = True
    m.inspect(DT - timedelta(minutes=30), False)
    panel["accounts"][0]["checkin_done"] = False
    assert m.inspect(DT, False)["checkin"] == "已签到"
    assert sum(p.endswith("/checkin") for p in calls) == 1


def test_alerts(worker):
    m, panel, cards, _ = worker
    panel["balance"] = 0
    m.inspect(DT, False)
    m.inspect(DT, False)
    assert len(cards) == 1
    panel["balance"] = 900
    m.inspect(DT, False)
    assert len(cards) == 2
    panel["balance"] = None
    assert "上次 900" in m.inspect(DT, False)["balance"]
    m.store.record("wb", "workbuddy_quota_exhausted")
    m.events()
    m.events()
    assert "密钥额度耗尽" in json.dumps(cards[-1], ensure_ascii=False)
    m.store.record("wb", "ok")
    m.events()
    assert "恢复" in json.dumps(cards[-1], ensure_ascii=False)


def test_unavailable_account_and_retries(worker):
    m, panel, cards, calls = worker
    panel["signed"] = False
    for _ in range(3):
        m.inspect(DT, False)
    assert sum(x.endswith("/checkin") for x in calls) == 2
    assert len(cards) == 1
    panel["accounts"][0].update(disabled=True, disabled_reason="401")
    assert "封禁" not in m.inspect(DT, False)["account"]
    panel["accounts"][0]["disabled_reason"] = "账号已封禁"
    assert "封禁" in m.inspect(DT, False)["account"]


def test_long_todo(worker):
    m, panel, cards, _ = worker
    panel["tasks"] = [dict(task_code=str(i), title=f"待办{i}", accept_status="accepted") for i in range(13)]
    s = m.inspect(DT, True)
    assert len(list(report(s))) == len(cards) == 4
    assert "积分未注明" in task_text(panel["tasks"][0])


def test_manual_signup_and_consent(worker):
    m, panel, _, calls = worker
    panel["tasks"] = [
        dict(task_code="Library_read", title="阅读", description="打开资料库", credit=100, accept_status="not_accepted"),
        dict(task_code="first_buddy", title="协议", accept_status="not_accepted"),
    ]
    s = m.inspect(DT, True)
    assert "先在任务中心接取" not in s["todo"][0]
    assert "打开资料库" in s["todo"][0] and "奖励 100 积分" in s["todo"][0]
    assert "先在任务中心接取" in s["todo"][1]
    assert not any(p.endswith("/auto") for p in calls)


def test_gateway_fallback_and_replay(tmp_path):
    path = str(tmp_path / "events.db")
    settings = Settings(("user",), "admin", workbuddy_enabled=True, workbuddy_key="key",
                        workbuddy_model="text", monitor_db=path, l2_key="ark", l2_model="model",
                        l2_fallback_enabled=True)
    wb = httpx.MockTransport(lambda req: httpx.Response(503, json={"error": {"code": "unavailable"}}))
    ark = httpx.MockTransport(lambda req: httpx.Response(200, json={
        "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}))
    with TestClient(create_app(settings, transport=ark, workbuddy_transport=wb)) as client:
        for _ in range(2):
            resp = client.post("/v1/chat/completions", headers={"Authorization": "Bearer user"},
                               json={"model": "doubao-gateway", "messages": [{"role": "user", "content": "test"}]})
            assert resp.status_code == 200
        assert resp.headers["X-Gateway-Reused"] == "true"
        assert client.get("/admin/monitor/status").status_code == 401
        headers = {"Authorization": "Bearer admin"}
        assert client.post("/admin/monitor/check", headers=headers).status_code == 202
        assert client.get("/admin/monitor/status", headers=headers).status_code == 200
    store = Store(path)
    assert store.stats(now().date().isoformat()) == {"wb": [0, 1], "gateway": [1, 1], "fallback": 1, "images": 0}
    assert store.stats("2000-01-01")["gateway"] == [0, 0]
