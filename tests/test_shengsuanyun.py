"""Offline V3 contract tests. No provider credentials or live transport."""
import asyncio
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import ark_budget
from app.config import SSY_MINI, Settings
from app.errors import GatewayError
from app.failover import L3_REASONS
from app.main import create_app
from app.monitor import Monitor
from app.monitor_store import now
from app.pool_health import pool_key
from scripts.benchmark_listingo import image
from test_failover import ADMIN, BODY, HEAD, PATH, Rig, ok


class V3(Rig):
    def __init__(self, path, **options):
        defaults = dict(ssy_enabled=True, ssy_key="ssy-only", ssy_price_model=SSY_MINI,
                        ssy_input_per_million="0.8", ssy_output_per_million="8",
                        ssy_input_bound=262144, ssy_output_bound=32768)
        super().__init__(path, "empty", **{**defaults, **options})
        self.third = ok
        self.app = create_app(self.s, transport=httpx.MockTransport(self.paid),
                              workbuddy_transport=httpx.MockTransport(self.wb),
                              ssy_transport=httpx.MockTransport(self.ssy))

    def ssy(self, req):
        self.calls.append("ssy")
        assert str(req.url) == self.s.ssy_url
        assert req.headers["Authorization"] == "Bearer ssy-only"
        assert "X-Tenant-ID" not in req.headers
        payload = json.loads(req.content)
        assert payload["model"] == SSY_MINI and "service_tier" not in payload
        assert payload["stream"] is False and payload["thinking"] == {"type": "disabled"}
        assert payload["max_tokens"] <= self.s.ssy_output_bound
        assert payload["response_format"] == {"type": "json_object"}
        return self.third()


def post(client, **overrides):
    return client.post(PATH, headers={**HEAD, "X-Request-ID": "trace-001"}, json={**BODY, **overrides})


def verify(response, reason):
    assert response.status_code == 200, response.text
    assert response.json()["model"] == BODY["model"]
    assert response.headers["X-Gateway-Upstream"] == "l3_shengsuanyun"
    assert response.headers["X-Gateway-Fallback-Reason"] == reason
    assert reason in L3_REASONS


def timeout():
    raise httpx.ConnectTimeout("no connection")


@pytest.mark.parametrize("options,ark,reason", [
    (dict(ark_enabled=False), None, "ark_disabled"),
    (dict(l2_fallback_enabled=False), None, "ark_disabled"),
    (dict(l2_key="", l2_model=""), None, "ark_disabled"),
    (dict(ark_daily_cny="0.001"), None, "ark_budget_exhausted"),
    ({}, timeout, "ark_connect_timeout"),
    ({}, lambda: httpx.Response(401), "ark_auth_error"),
    ({}, lambda: httpx.Response(403, json={"error": {"code": "InvalidApiKey"}}), "ark_auth_error"),
])
def test_routes_and_independent_ledgers(tmp_path, options, ark, reason):
    rig = V3(tmp_path, **options)
    rig.ark = ark
    with TestClient(rig.app) as client:
        assert BODY["model"] in [m["id"] for m in client.get("/v1/models", headers=HEAD).json()["data"]]
        verify(post(client), reason)
        assert rig.calls == (["wb", "ark", "ssy"] if ark else ["wb", "ssy"])
        report = client.get("/admin/capacity", headers=ADMIN)
        assert "ssy-only" not in report.text
        channels = report.json()["channels"]
        info = channels["listingo_shengsuanyun"]
        assert info["enabled"] and info["last_outcome"] == "ok"
        assert info["last_hour"][reason] == info["last_hour"]["executions"] == 1
        assert info["budget"]["spent_cny"] == .0024 and info["budget"]["reserved_cny"] == 0
        if ark:
            assert channels["listingo_ark"]["budget"]["reserved_cny"] == 0
            assert channels["listingo_ark"]["budget"]["spent_cny"] == 0
        with rig.db.db() as db:
            row = db.execute("SELECT trace,wb_reason,reason FROM listingo_shengsuanyun").fetchone()
            assert row == (hashlib.sha256(b"trace-001").hexdigest()[:16], "workbuddy_quota_exhausted", reason)
        rig.failure = None
        assert post(client).headers["X-Gateway-Upstream"] == "l1_workbuddy"


def test_ark_circuit_and_recovery(tmp_path):
    rig = V3(tmp_path)
    rig.ark = timeout
    with TestClient(rig.app) as client:
        for _ in range(3):
            verify(post(client), "ark_connect_timeout")
        verify(post(client), "ark_circuit_open")
        assert rig.calls.count("ark") == 3
        rig.app.state.failover.ark_circuit.open_until = 0
        rig.ark = ok
        assert post(client).headers["X-Gateway-Upstream"] == "l2_official"
        assert rig.app.state.failover.ark_circuit.state == "closed"


@pytest.mark.parametrize("fault", [403, 429, 500, 503, 504, 200, httpx.ReadTimeout, httpx.WriteTimeout,
                                    httpx.ReadError, httpx.PoolTimeout])
def test_ark_unknown_or_policy_is_terminal(tmp_path, fault):
    rig = V3(tmp_path)

    def fail():
        if isinstance(fault, int):
            return httpx.Response(fault, json={"error": {"code": "forbidden"}})
        raise fault("unknown")
    rig.ark = fail
    with TestClient(rig.app) as client:
        for _ in range(2):
            assert post(client).json()["error"]["code"] == "ark_unavailable"
        assert rig.calls == ["wb", "ark"]
        assert rig.app.state.failover.budget.status()["reserved_cny"] == .004


@pytest.mark.parametrize("field,value", [
    ("ssy_key", ""), ("ssy_price_model", "wrong"), ("ssy_input_per_million", ""),
    ("ssy_input_bound", 100), ("ssy_model", "other"), ("ssy_daily_cny", "0"),
])
def test_missing_approval_or_price(tmp_path, field, value):
    rig = V3(tmp_path, ark_enabled=False, **{field: value})
    with TestClient(rig.app) as client:
        assert post(client).json()["error"]["code"] == "shengsuanyun_disabled"
        assert rig.calls == ["wb"]


def test_key_isolation_and_tasks(tmp_path):
    rig = V3(tmp_path, ark_enabled=False)
    for key in ("admin", "private", "general", "scoped", "wb", "ark"):
        with pytest.raises(ValueError):
            replace(rig.s, ssy_key=key)
    with TestClient(rig.app) as client:
        for token in ("general", "legacy"):
            assert client.post(PATH, headers={**HEAD, "Authorization": "Bearer " + token}, json=BODY).status_code == 403
        for task in ("hosted", "auxiliary"):
            headers = {**HEAD, "X-Listingo-Task-Type": task}
            assert client.post(PATH, headers=headers, json=BODY).status_code == 403
            assert client.post(PATH, headers=headers, json={**BODY, "model": "doubao-workbuddy-only"}).status_code == 503
        rig.failure = 403, "key_expired"
        assert post(client).status_code == 502
        assert rig.calls == ["wb"] * 3


def test_unknown_l3_charge_across_restart(tmp_path, monkeypatch):
    rig = V3(tmp_path, ark_enabled=False, ssy_daily_cny="0.48")
    rig.third = lambda: httpx.Response(500)
    with TestClient(rig.app) as client:
        for _ in range(2):
            r = post(client)
            assert r.json()["error"]["code"] == "shengsuanyun_failed" and "Retry-After" in r.headers
        assert rig.calls == ["wb", "ssy"]
    tomorrow = now() + timedelta(days=1)
    monkeypatch.setattr(ark_budget, "now", lambda: tomorrow)
    with TestClient(rig.app) as client:
        assert post(client).json()["error"]["code"] == "shengsuanyun_budget_exhausted"
        assert rig.app.state.failover.ssy_budget.status()["reserved_cny"] == pytest.approx(.4718592)
        assert rig.calls == ["wb", "ssy", "wb"]


def test_vision_and_unsettled_usage(tmp_path):
    rig = V3(tmp_path, ark_enabled=False)
    rig.third = lambda: ok(None)
    with TestClient(rig.app) as client:
        verify(post(client, messages=[{"role": "user", "content": [image("1234", "red")]}]), "ark_disabled")
        assert rig.app.state.failover.ssy_budget.status()["reserved_cny"] > 0
        assert rig.calls == ["wb", "ssy"]


def test_monitor_alert_dedup_and_recovery(tmp_path):
    rig = V3(tmp_path)
    monitor = Monitor(rig.db, None, {"WORKBUDDY_BASE_URL": "http://mock"})
    cards = []
    monitor.deliver = lambda card: cards.append(card) or True
    for name in ("started", "started", "budget_warning", "budget_warning", "budget_exhausted",
                 "failed", "failed", "ok", "budget_ok", "unsettled"):
        rig.db.record("listingo", "shengsuanyun_" + name)
    rig.db.record("listingo", "ok")
    monitor.events()
    monitor.events()
    assert len(cards) == 8
    assert rig.db.get("alarm:listingo_ssy_billing") and not rig.db.get("alarm:listingo_ssy")


@pytest.mark.parametrize("limit", [1, 12])
def test_mixed_capacity_merge_and_isolation(tmp_path, limit):
    async def exercise():
        rig = V3(tmp_path, listingo_concurrency=12, workbuddy_concurrency=12,
                 ark_concurrency=12, ssy_concurrency=limit)
        release, ready = asyncio.Event(), asyncio.Event()
        active = []

        async def hold(name):
            active.append(name)
            if len(active) == (12 if limit == 12 else 1):
                ready.set()
            await release.wait()
            return ok()

        async def wb(req):
            if int(req.headers["X-Request-ID"]) < 4:
                return await hold("wb")
            return rig.wb(req)

        async def ark(req):
            if int(req.headers["X-Request-ID"]) < 8:
                return await hold("ark")
            return httpx.Response(401)

        async def ssy(req):
            return await hold("ssy")

        app = create_app(rig.s, transport=httpx.MockTransport(ark), workbuddy_transport=httpx.MockTransport(wb),
                         ssy_transport=httpx.MockTransport(ssy))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
                def request(i):
                    headers = {**HEAD, "X-Tenant-ID": f"{i:064x}", "X-Request-ID": str(i)}
                    payload = BODY
                    if i < 4:
                        headers["X-Listingo-Task-Type"] = "hosted" if i < 2 else "auxiliary"
                        payload = {**BODY, "model": "doubao-workbuddy-only"}
                    return client.post(PATH, headers=headers, json=payload)

                tasks = [asyncio.create_task(request(i)) for i in (range(12) if limit == 12 else [11])]
                try:
                    await asyncio.wait_for(ready.wait(), 5)
                    duplicate = asyncio.create_task(request(11))
                    rejected = await request(12)
                    assert rejected.status_code == 503 and rejected.headers["Retry-After"] == "5"
                    channels = (await client.get("/admin/capacity", headers=ADMIN)).json()["channels"]
                    if limit == 12:
                        assert channels["listingo_global"]["available"] == 0
                        assert channels["listingo_global"]["peak_executing"] == 12
                        assert active.count("wb") == active.count("ark") == active.count("ssy") == 4
                    else:
                        assert rejected.json()["error"]["code"] == "shengsuanyun_busy"
                        assert active == ["ssy"]
                finally:
                    release.set()
                results = await asyncio.gather(*tasks, duplicate)
                assert all(r.status_code == 200 for r in results)
                assert results[-1].headers["X-Gateway-Reused"] == "true"
                assert app.state.router.metrics.running["listingo_global"] == 0
                assert not app.state.failover.ssy_running and not app.state.failover.running
    asyncio.run(exercise())


def test_no_bypass_on_unknown_workbuddy_or_stale_evidence(tmp_path):
    rig = V3(tmp_path, ark_enabled=False)
    with TestClient(rig.app) as client:
        rig.failure = httpx.WriteTimeout("unknown")
        assert post(client).status_code == 504
        rig.failure = 503, "no_healthy_account"
        assert post(client).status_code == 504
        rig.db.put(pool_key("scoped"), {})
        assert post(client, max_tokens=42).status_code == 503
        assert rig.calls == ["wb", "wb"]


def test_insufficient_time_for_l3(tmp_path):
    rig = V3(tmp_path, l2_timeout=1, total_timeout=3)
    rig.ark = timeout
    with TestClient(rig.app) as client:
        assert post(client).json()["error"]["code"] == "request_timeout"
        assert rig.calls == ["wb", "ark"]
        assert rig.app.state.failover.ssy_budget.status()["reserved_cny"] == 0


def test_budget_competition_and_rollover(tmp_path, monkeypatch):
    rig = V3(tmp_path, ssy_daily_cny="0.48")
    budget = ark_budget.ShengsuanyunBudget(rig.s)
    budget.initialize()

    def reserve(i):
        try:
            return budget.reserve(str(i), "ark_budget_exhausted", 32768,
                                  wb_reason="workbuddy_no_available_account")[0]
        except GatewayError as exc:
            assert exc.code == "shengsuanyun_budget_exhausted"
            return None

    with ThreadPoolExecutor(max_workers=12) as workers:
        winners = [v for v in workers.map(reserve, range(12)) if v]
    assert len(winners) == 1
    assert budget.settle(winners[0], dict(prompt_tokens=200000, completion_tokens=32000, total_tokens=232000), 32768)
    assert budget.status()["spent_cny"] == .416 and not reserve(13)
    tomorrow = now() + timedelta(days=1)
    monkeypatch.setattr(ark_budget, "now", lambda: tomorrow)
    assert budget.status()["spent_cny"] == 0 and reserve(14)


def test_ark_balance_runs_out_then_ssy_takes_over(tmp_path):
    rig = V3(tmp_path, ark_daily_cny="0.004")
    with TestClient(rig.app) as client:
        assert post(client).headers["X-Gateway-Upstream"] == "l2_official"
        verify(post(client), "ark_budget_exhausted")
        channels = client.get("/admin/capacity", headers=ADMIN).json()["channels"]
        assert channels["listingo_ark"]["budget"]["spent_cny"] == .001
        assert channels["listingo_shengsuanyun"]["budget"]["spent_cny"] == .0024
        assert rig.calls == ["wb", "ark", "wb", "ssy"]
    stats = rig.db.stats(now().date().isoformat())
    assert stats["fallback"] == stats["shengsuanyun"] == 1


def test_ssy_rollback_and_l2_stop_conditions(tmp_path):
    rig = V3(tmp_path, ssy_enabled=False)
    rig.ark = timeout
    with TestClient(rig.app) as client:
        assert post(client).json()["error"]["code"] == "ark_unavailable"
        assert rig.calls == ["wb", "ark"]
        assert not client.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo_shengsuanyun"]["enabled"]


@pytest.mark.parametrize("finish,code", [("content_filter", "upstream_content_filtered"), ("length", "invalid_json")])
def test_ark_already_generated(tmp_path, finish, code):
    rig = V3(tmp_path)
    rig.ark = lambda: httpx.Response(200, json={"choices": [{"message": {"content": "x"}, "finish_reason": finish}]})
    with TestClient(rig.app) as client:
        assert post(client).json()["error"]["code"] == code
        assert rig.calls == ["wb", "ark"]
        assert rig.app.state.failover.budget.status()["reserved_cny"] > 0


def test_no_ssy_dispatch_when_ledger_cannot_release(tmp_path, monkeypatch):
    rig = V3(tmp_path)
    rig.ark = timeout
    with TestClient(rig.app) as client:
        def fail(ticket):
            return False
        monkeypatch.setattr(rig.app.state.failover.budget, "release_unsent", fail)
        assert post(client).json()["error"]["code"] == "ark_disabled"
        assert rig.calls == ["wb", "ark"]


def test_ark_ledger_failure_is_not_a_configuration_switch(tmp_path):
    rig = V3(tmp_path)
    with TestClient(rig.app) as client:
        rig.app.state.failover.budget.failed = True
        assert post(client).json()["error"]["code"] == "ark_disabled"
        assert rig.calls == ["wb"]


def test_third_provider_env(monkeypatch):
    monkeypatch.setattr("app.config.load_dotenv", lambda: None)
    monkeypatch.setattr("app.config.os.environ", {
        "GATEWAY_API_KEYS": "general", "GATEWAY_ADMIN_TOKEN": "admin",
        "LISTINGO_SHENGSUANYUN_API_KEY": "independent",
        "LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED": "true",
        "LISTINGO_SHENGSUANYUN_BASE_URL": "https://router.shengsuanyun.com/api/projects/project1/v1/chat/completions",
    })
    settings = Settings.from_env()
    assert settings.ssy_enabled and settings.ssy_key == "independent" and "independent" not in repr(settings)
    assert settings.ssy_daily_cny == "10" and settings.ssy_concurrency == 12
    assert settings.ssy_model == SSY_MINI and not ark_budget.ShengsuanyunBudget(settings).configured
    with pytest.raises(ValueError):
        replace(settings, ssy_url="https://not-a-provider.invalid/api/v1/chat/completions")
