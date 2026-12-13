"""Offline panel scenarios. All model, task and notification calls are simulated."""
import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta

import httpx
import pytest

from app.monitor import Monitor
from app.monitor_store import CST, Store

MORNING = datetime(2026, 12, 13, 6, tzinfo=CST)
REPORT = MORNING.replace(hour=8)
FIRST = "private-user-A"
SECOND = "private-user-B"
THIRD = "private-user-C"
AUTO = "Model_chat_GLM5.2"


class Panel:
    def __init__(self):
        self.rows = [{"uid": FIRST}]
        self.balances = {FIRST: 1000, SECOND: 2000, THIRD: 3000}
        self.calls = Counter()
        self.accepted = set()
        self.fail = set()
        self.sent = []
        self.environment = {"WORKBUDDY_BASE_URL": "http://panel", "WORKBUDDY_PANEL_TOKEN": "private-token",
                            "GATEWAY_ADMIN_TOKEN": "admin"}

    def api(self, path, payload=None, gateway=False, timeout=15, params=None):
        if gateway:
            self.calls[path] += 1
            return {"workbuddy": {"state": "closed"}}
        if path == "/overview":
            return {"accounts": self.rows}
        if path == "/credit_log":
            uid, action = params["uid"], "ledger"
            assert datetime.fromtimestamp(params["from"], CST).hour == 0
        else:
            _, collection, uid, action = path.split("/", 3)
            assert collection == "accounts"
        self.calls[uid, action] += 1
        if (uid, action) in self.fail:
            raise httpx.ReadTimeout("unavailable")
        if action == "ledger":
            return {"total": 250 if uid == FIRST else 300,
                    "by_source": [{"key": "checkin", "credit": 50}, {"key": "task", "credit": 200}]}
        if action == "checkin":
            return {"checkin_done": True}
        if action == "balance":
            return {"credits": self.balances[uid]}
        if action == "tasks":
            return {"tasks": [
                {"task_code": AUTO, "title": "每日对话", "target": 1, "credit": 100},
                {"task_code": "Library_read", "title": "新手奖励", "claimable": uid in self.accepted,
                 "accept_status": "completed" if uid in self.accepted else "not_accepted"},
                {"task_code": "first_buddy", "title": "需本人同意", "accept_status": "not_accepted"},
                {"task_code": "done", "claimable": True, "claimed": True},
            ]}
        if action == "tasks/accept":
            assert payload == {"task_codes": ["Library_read"]}
            self.accepted.add(uid)
            return {"ok": True}
        if action == "tasks/auto":
            assert payload == {"task_code": AUTO}
            return {"ok": True, "claimed": True, "credit": 100}
        if action == "tasks/claim":
            assert payload == {"task_code": "Library_read"}
            return {"ok": True, "credit": 50}
        pytest.fail(path)

    def worker(self, store):
        monitor = Monitor(store, None, self.environment)
        monitor.api = self.api
        monitor.deliver = lambda card: self.sent.append(json.dumps(card, ensure_ascii=False)) or True
        return monitor


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr("app.monitor.time.sleep", lambda _: None)
    panel = Panel()
    panel.store = Store(tmp_path / "monitor.db")
    return panel


def test_new_binding_before_scheduled_time_and_restart(panel):
    monitor = panel.worker(panel.store)
    monitor.tick(MORNING)
    panel.rows.extend([{"uid": SECOND}, {"uid": SECOND}])
    monitor.tick(MORNING + timedelta(minutes=5))
    for uid in (FIRST, SECOND):
        for action in ("checkin", "tasks/accept", "tasks/auto", "tasks/claim"):
            assert panel.calls[uid, action] == 1
    assert not panel.sent
    panel.rows.reverse()
    restarted = panel.worker(panel.store)
    restarted.tick(REPORT)
    snapshot = panel.store.get("latest")
    assert snapshot["balance"] == "3000 积分" and snapshot["income"] == "550 积分"
    assert snapshot["summary"]["signed"] == 2 and snapshot["summary"]["count"] == 2
    assert [item["balance_credits"] for item in snapshot["accounts"]] == [1000, 2000]
    assert panel.calls["/admin/workbuddy/probe"] == 1
    assert len(panel.sent) == 1
    for text in ("账号 01", "账号 02", "需本人同意", "新手奖励", "已领奖 4 项", "550 积分"):
        assert text in panel.sent[0]
    for private in (FIRST, SECOND, "private-token"):
        assert private not in panel.sent[0] and private not in json.dumps(snapshot)
    for uid in (FIRST, SECOND):
        for action in ("checkin", "tasks/accept", "tasks/auto", "tasks/claim", "ledger"):
            assert panel.calls[uid, action] == 1
    restarted.tick(MORNING + timedelta(days=1))
    assert panel.calls[SECOND, "checkin"] == 1
    restarted.tick(MORNING.replace(hour=7, minute=30) + timedelta(days=1))
    assert panel.calls[SECOND, "checkin"] == panel.calls[SECOND, "tasks/auto"] == 2


def test_after_last_report_bind_and_rebind(panel):
    worker = panel.worker(panel.store)
    late = REPORT.replace(hour=21)
    worker.tick(late)
    panel.rows.append({"uid": SECOND})
    worker.tick(late + timedelta(minutes=5))
    assert panel.calls[SECOND, "tasks/claim"] == panel.calls[SECOND, "checkin"] == 1
    panel.rows.pop()
    worker.tick(late + timedelta(minutes=10))
    panel.rows.append({"uid": SECOND})
    worker.tick(late + timedelta(minutes=15))
    assert panel.calls[SECOND, "tasks/auto"] == panel.calls[SECOND, "checkin"] == 1
    assert panel.calls["/admin/workbuddy/probe"] == 1
    assert len(panel.sent) == 1


def test_legacy_state_does_not_reissue_paid_tasks(panel):
    key = "account:" + hashlib.sha256(FIRST.encode()).hexdigest()
    panel.store.put(key, dict(day=REPORT.date().isoformat(), signed=True, tries=1, tried=[AUTO],
                              claimed={"Library_read": "新手奖励 +50 积分"}, last=None, scanned=True))
    panel.rows.append({"uid": SECOND})
    panel.worker(panel.store).inspect(REPORT, True)
    for action in ("checkin", "tasks/accept", "tasks/auto", "tasks/claim"):
        assert panel.calls[FIRST, action] == 0 and panel.calls[SECOND, action] == 1


def test_per_account_failure_isolation_and_recovery(panel):
    panel.rows.extend([{"uid": SECOND}, {"uid": THIRD}])
    m = panel.worker(panel.store)
    m.inspect(REPORT, False)
    panel.rows[1]["disabled"] = True
    panel.fail.add((FIRST, "balance"))
    state = m.inspect(REPORT, False)
    assert state["summary"]["balance_credits"] == 3000 and "1/3" in state["balance"]
    assert "上次 1000" in state["accounts"][0]["balance"]
    assert panel.calls[SECOND, "balance"] == 1 and panel.calls[THIRD, "balance"] == 2
    assert len(panel.sent) == 2
    m.inspect(REPORT, False)
    assert len(panel.sent) == 2
    panel.fail.clear()
    m.inspect(REPORT, False)
    assert len(panel.sent) == 3 and "账号 01" in panel.sent[-1] and "已恢复" in panel.sent[-1]
    panel.rows[1]["disabled"] = False
    m.inspect(REPORT, False)
    assert len(panel.sent) == 4 and "账号 02" in panel.sent[-1]


def test_auto_timeout_and_checkin_retries_independent(panel):
    panel.rows.append({"uid": SECOND})
    panel.fail.update([(FIRST, "tasks/auto"), (FIRST, "checkin")])
    m = panel.worker(panel.store)
    for _ in range(3):
        m.inspect(REPORT, False)
    m.inspect(REPORT, True)
    assert panel.calls[FIRST, "checkin"] == 2 and panel.calls[SECOND, "checkin"] == 1
    assert panel.calls[FIRST, "tasks/auto"] == panel.calls[SECOND, "tasks/auto"] == 1
    assert panel.calls[SECOND, "tasks/claim"] == 1


@pytest.mark.parametrize("mode", ["*", SECOND])
def test_explicit_scope_and_disabled_actions(panel, mode):
    panel.rows.append({"uid": SECOND})
    panel.environment.update(WORKBUDDY_MONITOR_UID=mode, WORKBUDDY_TASKS_ENABLED="false",
                             WORKBUDDY_CHECKIN_ENABLED="false")
    s = panel.worker(panel.store).inspect(REPORT, True)
    assert s["summary"]["count"] == (2 if mode == "*" else 1)
    assert panel.calls[SECOND, "balance"] == 1 and panel.calls[FIRST, "balance"] == int(mode == "*")
    for uid in (FIRST, SECOND):
        for action in ("checkin", "tasks/accept", "tasks/auto", "tasks/claim"):
            assert not panel.calls[uid, action]


def test_unusable_and_ineligible_accounts(panel):
    panel.rows = [{"uid": "../bad"}, {"uid": FIRST, "enterprise": True},
                  {"uid": SECOND, "realm": "global"}, {"uid": THIRD, "cooling": True}]
    s = panel.worker(panel.store).inspect(REPORT, True)
    assert s["summary"]["count"] == 3 and "discovery" in s["issues"]
    for uid in (FIRST, SECOND):
        assert panel.calls[uid, "balance"] == 1
        assert not panel.calls[uid, "checkin"] and not panel.calls[uid, "tasks"]
    assert not panel.calls[THIRD, "tasks/auto"] and panel.calls[THIRD, "tasks/claim"] == 1


def test_reward_unlocked_by_chat_is_claimed_on_discovery(panel):
    monitor = panel.worker(panel.store)
    requests = []

    def api(path, payload=None, **kwargs):
        if path.endswith("/tasks") and panel.calls[FIRST, "tasks/auto"]:
            return {"tasks": [{"task_code": "bonus", "title": "新手奖励", "claimable": True}]}
        if path.endswith("/tasks/claim") and payload["task_code"] == "bonus":
            requests.append("bonus")
            return {"ok": True, "credit": 25}
        return panel.api(path, payload, **kwargs)

    monitor.api = api
    s = monitor.inspect(MORNING, False)
    assert len(s["claimed"]) == 3 and requests == ["bonus"]
    monitor.inspect(REPORT, True)
    assert requests == ["bonus"] and panel.calls[FIRST, "tasks/auto"] == 1


def test_new_account_failed_reward_retries_without_repeating_chat(panel):
    panel.rows.append({"uid": SECOND})
    monitor = panel.worker(panel.store)
    panel.fail.add((SECOND, "tasks/claim"))
    s = monitor.inspect(MORNING, False)
    assert "tasks" in s["accounts"][1]["issues"]
    panel.fail.clear()
    s = monitor.inspect(MORNING + timedelta(minutes=5), False)
    assert len(s["accounts"][1]["claimed"]) == 2
    assert panel.calls[SECOND, "tasks/claim"] == 2
    assert panel.calls[SECOND, "tasks/auto"] == panel.calls[SECOND, "checkin"] == 1
    assert panel.calls[FIRST, "tasks/claim"] == 1


def test_no_accounts_then_bind_after_start(panel):
    panel.rows.clear()
    monitor = panel.worker(panel.store)
    assert "discovery" in monitor.inspect(MORNING, False)["issues"]
    panel.rows.append({"uid": THIRD})
    monitor.inspect(MORNING + timedelta(minutes=5), False)
    assert "已恢复" in panel.sent[-1]
    assert panel.calls[THIRD, "checkin"] == panel.calls[THIRD, "tasks/claim"] == 1
