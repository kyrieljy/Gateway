import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ark_budget
from app.ark_budget import ArkBudget
from app.config import Settings
from app.errors import GatewayError
from app.failover import classify_failure
from app.main import create_app
from app.monitor import Monitor
from app.monitor_store import Store, now
from app.pool_health import classify, pool_key, publish_pool, read_pool
from app.schemas import RESILIENT

PATH = "/v1/chat/completions"
HEAD = {"Authorization": "Bearer private", "X-Tenant-ID": "a"*64, "X-Listingo-Task-Type": "ordinary"}
BODY = {"model": RESILIENT, "messages": [{"role": "user", "content": "你好"}],
        "response_format": {"type": "json_object"}}
ADMIN = {"Authorization": "Bearer admin"}
USE = dict(prompt_tokens=500, completion_tokens=250, total_tokens=750)


def settings(tmp_path, **options):
    db = Store(tmp_path / "monitor.db")
    base = Settings(("general",), "admin", workbuddy_enabled=True, workbuddy_key="wb",
                    workbuddy_model="cn:demo", workbuddy_supports_vision=True,
                    listingo_api_keys=("private", "legacy"), listingo_workbuddy_key="scoped",
                    monitor_db=str(db.path), ark_enabled=True,
                    ark_clients=(hashlib.sha256(b"private").hexdigest(),),
                    l2_fallback_enabled=True, l2_key="ark", l2_model="fixed",
                    ark_daily_cny="1", ark_price_model="fixed", ark_input_per_million="1",
                    ark_output_per_million="2", ark_input_bound=2000, ark_output_bound=1000)
    return replace(base, **options)


def ok(usage=USE):
    return httpx.Response(200, json={"choices": [{"message": {"content": '{"商品":"杯子"}'},
                                                 "finish_reason": "stop"}], "usage": usage})


class Rig:
    def __init__(self, tmp_path, state="ready", **options):
        self.s = settings(tmp_path, **options)
        self.db = Store(self.s.monitor_db)
        self.publish(state)
        self.calls = []
        self.failure = (503, "no_healthy_account")
        self.ark = ok
        self.app = create_app(self.s, transport=httpx.MockTransport(self.paid),
                              workbuddy_transport=httpx.MockTransport(self.wb))

    def publish(self, state, **extra):
        self.db.put(pool_key("scoped"), {"at": time.time(), "models": {"demo": dict(state=state, **extra)}})

    def wb(self, req):
        assert req.headers["Authorization"] == "Bearer scoped"
        self.calls.append("wb")
        if isinstance(self.failure, Exception):
            raise self.failure
        if self.failure is None:
            return ok()
        status, code = self.failure
        return httpx.Response(status, json={"error": {"code": code}})

    def paid(self, req):
        self.calls.append("ark")
        assert req.headers["Authorization"] == "Bearer ark"
        body = json.loads(req.content)
        assert body["model"] == "fixed" and body["max_tokens"] <= self.s.ark_output_bound
        assert body["messages"] == BODY["messages"]
        return self.ark()


def test_identity_and_discovery(tmp_path):
    rig = Rig(tmp_path, "empty")
    with TestClient(rig.app) as client:
        for token in ("general", "legacy", "private"):
            hdr = {**HEAD, "Authorization": "Bearer " + token}
            ids = [v["id"] for v in client.get("/v1/models", headers=hdr).json()["data"]]
            assert (RESILIENT in ids) == (token == "private")
            if token != "private":
                assert client.post(PATH, headers=hdr, json=BODY).status_code == 403
        for task in ("hosted", "auxiliary", None, "bad"):
            hdr = dict(HEAD)
            if task:
                hdr["X-Listingo-Task-Type"] = task
            else:
                del hdr["X-Listingo-Task-Type"]
            assert client.post(PATH, headers=hdr, json=BODY).status_code in (400, 403)
        for name in HEAD:
            assert client.post(PATH, headers=list(HEAD.items())+[(name, HEAD[name])], json=BODY).status_code >= 400
        for tenant in ("", "A", "z"*64):
            assert client.post(PATH, headers={**HEAD, "X-Tenant-ID": tenant}, json=BODY).status_code == 403
        assert not rig.calls
        for task in ("hosted", "auxiliary", "ordinary"):
            c = client.post(PATH, headers={**HEAD, "X-Listingo-Task-Type": task},
                            json={**BODY, "model": "doubao-workbuddy-only"})
            assert c.status_code == 503
        assert "ark" not in rig.calls


@pytest.mark.parametrize("pool,expected", [
    ("auth", "workbuddy_auth_error"), ("empty", "workbuddy_quota_exhausted"),
    ("unavailable", "workbuddy_no_available_account"), ("limited", "workbuddy_rate_limited")
])
def test_group_evidence_recovery_and_settlement(tmp_path, pool, expected):
    rig = Rig(tmp_path, pool)
    if pool == "limited":
        rig.publish(pool, since=time.time()-1, until=time.time()+100)
        rig.failure = 429, "rate_limit_exceeded"
    with TestClient(rig.app) as client:
        result = client.post(PATH, headers=HEAD, json=BODY)
        assert result.status_code == 200
        assert result.headers["X-Gateway-Fallback-Reason"] == expected
        assert result.headers["X-Gateway-Upstream"] == "l2_official"
        assert result.headers["X-Gateway-Reused"] == "false"
        rig.failure = None
        rig.publish("ready")
        assert client.post(PATH, headers=HEAD, json=BODY).headers["X-Gateway-Upstream"] == "l1_workbuddy"
        assert rig.calls == ["wb", "ark", "wb"]
        info = client.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo_ark"]
        assert info["budget"]["spent_cny"] == .001 and info["budget"]["reserved_cny"] == 0
        assert info["paid_fallbacks"] == 1 and info["last_hour"][expected] == 1


def test_limit_boundary_and_earliest_eligible(tmp_path):
    def account(end):
        return {"cooling": True, "cool_kind": "soft_rate", "cool_remaining_sec": end}
    limited = classify([account(120),account(60)], "demo", 100, {})
    error = GatewayError(429, "workbuddy_rate_limited", "test")
    with pytest.raises(GatewayError) as exc:
        classify_failure(error, limited, False, 100)
    assert exc.value.retry_after == 60
    assert not classify_failure(error, classify([account(300), {}], "demo", 100, {}), False, 100)
    for stamp, wait in [(100,61), (160,10)]:
        extended = classify([account(180), account(wait)], "demo", stamp, limited)
        assert classify_failure(error, extended, False, stamp) == "workbuddy_rate_limited"
    rig = Rig(tmp_path)
    rig.publish("limited", since=time.time(), until=time.time()+15)
    rig.failure = 429, "rate_limit_exceeded"
    with TestClient(rig.app) as client:
        for _ in range(6):
            r = client.post(PATH, headers=HEAD, json=BODY)
            assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 15
        assert rig.app.state.router.listingo.circuit.state == "closed"
        assert rig.calls == ["wb"]*6


@pytest.mark.parametrize("status,code", [(429, "key_quota_exceeded"), (403, "key_expired"),
    (400, "content_blocked"), (503, "upstream_busy"), (400, "model_unavailable"),
    (503, "upstream_timeout"), (504, "timeout")])
def test_never_paid(tmp_path, status, code):
    rig = Rig(tmp_path, "empty")
    rig.failure = status, code
    with TestClient(rig.app) as client:
        r = client.post(PATH, headers=HEAD, json=BODY)
        assert r.status_code >= 400 and rig.calls == ["wb"]
        if "timeout" in code:
            assert r.status_code == 504 and r.headers["Retry-After"] == "225"


def test_timeout_distinction_and_half_open(tmp_path):
    rig = Rig(tmp_path)
    with TestClient(rig.app) as client:
        rig.failure = httpx.ReadTimeout("unknown")
        for n in range(3):
            r = client.post(PATH, headers=HEAD, json={**BODY, "max_tokens": 100+n})
            assert r.status_code == 504
        assert client.post(PATH, headers=HEAD, json={**BODY, "max_tokens": 101}).status_code == 504
        assert rig.calls == ["wb"]*3
        r = client.post(PATH, headers=HEAD, json=BODY)
        assert r.headers["X-Gateway-Fallback-Reason"] == "workbuddy_circuit_open"
        rig.app.state.router.listingo.circuit.open_until = 0
        rig.failure = None
        assert client.post(PATH, headers=HEAD, json=BODY).headers["X-Gateway-Upstream"] == "l1_workbuddy"
        rig.failure = httpx.ConnectTimeout("not sent")
        r = client.post(PATH, headers=HEAD, json={**BODY, "max_tokens": 250})
        assert r.headers["X-Gateway-Fallback-Reason"] == "workbuddy_connect_timeout"
        assert rig.calls == ["wb"]*3 + ["ark", "wb", "wb", "ark"]


@pytest.mark.parametrize("options", [dict(ark_daily_cny="0"),dict(ark_price_model="bad"),
                                    dict(ark_enabled=False), dict(l2_fallback_enabled=False),
                                    dict(ark_daily_cny=".003"), dict(ark_clients=())])
def test_no_authority_no_cost(tmp_path, options):
    rig = Rig(tmp_path, "empty", **options)
    with TestClient(rig.app) as client:
        assert client.post(PATH, headers=HEAD, json=BODY).status_code in (403, 503)
        assert "ark" not in rig.calls


def test_budget_race_restart_and_rollover(tmp_path, monkeypatch):
    s = settings(tmp_path, ark_daily_cny="0.004")
    budget = ArkBudget(s)
    budget.initialize()
    def compete(n):
        try:
            return budget.reserve(str(n), "workbuddy_circuit_open", 1000)[0]
        except GatewayError as e:
            assert e.code == "ark_budget_exhausted"
    with ThreadPoolExecutor(max_workers=4) as pool:
        winners = list(filter(None, pool.map(compete, range(4))))
    assert len(winners) == 1
    tomorrow = now()+timedelta(days=1)
    monkeypatch.setattr(ark_budget, "now", lambda: tomorrow)
    budget = ArkBudget(s)
    assert budget.status()["remaining_cny"] == 0
    assert budget.reconciliation_status() == dict(known=True, unresolved=1, overdue=1, prior_days=1)
    assert not budget.settle(winners[0], None, 1000)
    assert budget.settle(winners[0], USE, 1000)
    assert budget.status()["remaining_cny"] == .004


def test_ark_fault_holds_and_never_retries(tmp_path):
    rig = Rig(tmp_path, "empty", ark_daily_cny="0.004")
    rig.ark = lambda: httpx.Response(500)
    with TestClient(rig.app) as client:
        assert client.post(PATH, headers=HEAD, json=BODY).json()["error"]["code"] == "ark_unavailable"
        assert client.post(PATH, headers=HEAD, json=BODY).status_code == 503
        assert client.post(PATH, headers=HEAD, json={**BODY, "temperature": 0}).status_code == 429
        assert rig.calls == ["wb","ark","wb"]
        assert rig.app.state.failover.budget.status()["reserved_cny"] == .004
        assert rig.app.state.failover.running == 0


def test_monitor_evidence_and_alerts(tmp_path):
    s = settings(tmp_path)
    db = Store(s.monitor_db)
    env = dict(WORKBUDDY_BASE_URL="http://mock", LISTINGO_WORKBUDDY_API_KEY="scoped")
    monitor = Monitor(db, None, env)
    row = dict(realm="cn", groups=["g"], credits=100, cooling=True, cool_kind="soft_rate",
               cool_remaining_sec=80)
    key = dict(secret="scoped", enabled=True, groups=["g"], models=["demo"],
               daily_limit={"requests": 10}, total_limit={}, today={"requests": 0})
    rows = [row, dict(row, cooling=False), dict(row, groups=["other"])]
    monitor.api = lambda path, **kwargs: {"keys":[key], "accounts":rows}
    def state():
        publish_pool(monitor)
        return read_pool(s.monitor_db, "scoped", "demo").get("state")
    assert state() == "ready"
    rows[1]["rate_limited_models"] = [{"kind":"rate_limit", "model":"demo",
                                      "until":(now()+timedelta(seconds=120)).isoformat()}]
    assert state() == "limited"
    assert not read_pool(s.monitor_db, "scoped", "wrong")
    for a in rows[:2]:
        a["disabled"] = True
    assert state() == "auth"
    key["today"]["requests"] = 10
    assert state() is None
    assert "scoped" not in str(db.get(pool_key("scoped")))
    sent = []
    monitor.deliver = lambda card: sent.append(card) or True
    for event in ("ark_started", "ark_started", "ark_budget_warning", "ark_budget_warning", "ok"):
        db.record("listingo", event)
    monitor.events()
    assert len(sent) == 3
    monitor.events()
    assert len(sent) == 3


def test_stale_missing_or_ambiguous_snapshot(tmp_path):
    rig = Rig(tmp_path)
    with TestClient(rig.app) as client:
        for value in ({}, {"at":time.time()-15,"models":{"demo":{"state":"empty"}}},
                      {"at":time.time(),"models":{"demo":{"state":"unknown"}}}):
            rig.db.put(pool_key("scoped"), value)
            response = client.post(PATH, headers=HEAD, json=BODY)
            assert response.status_code == 503
        assert rig.calls == ["wb"]*3


def test_merged_isolated_and_released(tmp_path):
    async def exercise():
        rig = Rig(tmp_path, "empty", ark_concurrency=1)
        started, release = asyncio.Event(), asyncio.Event()
        async def paid(req):
            rig.calls.append("ark")
            started.set()
            await release.wait()
            return ok()
        app = create_app(rig.s, transport=httpx.MockTransport(paid), workbuddy_transport=httpx.MockTransport(rig.wb))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
                first = asyncio.create_task(client.post(PATH, headers=HEAD, json=BODY))
                await asyncio.wait_for(started.wait(), 2)
                other = asyncio.create_task(client.post(PATH, headers=HEAD, json=BODY))
                r = await client.post(PATH, headers={**HEAD, "X-Tenant-ID":"b"*64}, json=BODY)
                assert r.status_code == 503 and r.json()["error"]["code"] == "ark_busy"
                assert r.headers["Retry-After"] == "5"
                release.set()
                a, b = await asyncio.gather(first, other)
                assert a.status_code == b.status_code == 200
                assert b.headers["X-Gateway-Reused"] == "true"
                assert rig.calls == ["wb", "ark", "wb"]
                assert app.state.failover.running == app.state.router.listingo.running == 0
                assert app.state.failover.budget.status()["spent_cny"] == .001
    asyncio.run(exercise())


def test_invalid_image_and_short_deadline(tmp_path):
    rig = Rig(tmp_path, "empty", total_timeout=5)
    with TestClient(rig.app) as client:
        assert client.post(PATH, headers=HEAD, json=BODY).status_code == 504
        assert rig.calls == ["wb"]
        lane = rig.app.state.router.listingo
        lane.last_error = "workbuddy_timeout"
        lane.circuit.failure(force_open=True)
        image = {"type":"image_url", "image_url":{"url":"not-an-image"}}
        r = client.post(PATH, headers=HEAD, json={**BODY,"messages":[{"role":"user","content":[image]}]})
        assert r.status_code == 400 and rig.calls == ["wb"]
        assert rig.app.state.failover.budget.status()["reserved_cny"] == 0


def test_mini_pricing_twelve_concurrent(tmp_path):
    async def run():
        rig = Rig(tmp_path, "empty", ark_concurrency=12, listingo_concurrency=12, workbuddy_concurrency=12,
                  l2_model=ark_budget.SEED_MINI, ark_price_model=ark_budget.SEED_MINI, ark_daily_cny="10",
                  ark_input_per_million="0.8", ark_output_per_million="8",
                  ark_input_bound=229376, ark_output_bound=32768)
        assert not ArkBudget(replace(rig.s, ark_input_per_million="0.2")).configured
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def paid(req):
            body = json.loads(req.content)
            assert body["service_tier"] == "default" and body["thinking"]["type"] == "disabled"
            assert body["max_tokens"] == 32768
            calls.append(1)
            if len(calls) == 12:
                started.set()
            await release.wait()
            return ok()
        app = create_app(rig.s, transport=httpx.MockTransport(paid), workbuddy_transport=httpx.MockTransport(rig.wb))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
                def post(i):
                    return client.post(PATH, headers={**HEAD, "X-Tenant-ID": f"{i:064x}"}, json=BODY)
                tasks = [asyncio.create_task(post(i)) for i in range(12)]
                try:
                    await asyncio.wait_for(started.wait(), 5)
                    assert (await post(12)).json()["error"]["code"] == "ark_busy"
                    assert app.state.failover.budget.status()["reserved_cny"] == pytest.approx(5.3477376)
                finally:
                    release.set()
                assert all(r.status_code == 200 for r in await asyncio.gather(*tasks))
                assert len(calls) == 12 and app.state.failover.running == 0
                assert app.state.failover.budget.status()["spent_cny"] == pytest.approx(.0072)
    asyncio.run(run())
    for inp, rate in [(32000, 200), (32001, 400), (128000, 400), (128001, 800)]:
        assert ark_budget.mini_cost(inp, 123) == (inp + 1230) * rate


def test_v1_key_errors_are_not_paid_authorization(tmp_path):
    rig = Rig(tmp_path, "empty")
    rig.failure = 429, "key_quota_exceeded"
    with TestClient(rig.app) as client:
        assert client.post(PATH, headers=HEAD, json={**BODY, "model":"doubao-workbuddy-only"}).status_code == 429
        assert client.post(PATH, headers=HEAD, json=BODY).status_code == 429
        assert rig.calls == ["wb"]
