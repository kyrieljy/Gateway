import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.capacity import Capacity
from app.config import Settings
from app.main import create_app
from app.monitor import Monitor
from app.monitor_store import Store, now
from scripts.benchmark_listingo import image

CONFIG = Settings(("other",), "admin", workbuddy_enabled=True, workbuddy_key="general-wb",
                  workbuddy_model="text", workbuddy_vision_model="vision", workbuddy_supports_vision=True,
                  listingo_api_keys=("one", "two"), listingo_workbuddy_key="restricted",
                  l2_fallback_enabled=True, l2_key="paid", l2_model="ark", workbuddy_cooldown=.03)
PATH = "/v1/chat/completions"
ADMIN = {"Authorization": "Bearer admin"}
AUTH = {"Authorization": "Bearer one", "X-Tenant-ID": "t1"}
NORMAL = {"Authorization": "Bearer other"}
BODY = {"model": "doubao-workbuddy-only", "messages": [{"role": "user", "content": "private"}]}


def visual(label="1234"):
    return {**BODY, "messages": [{"role": "user", "content": [image(label, "red")]}]}


def ok(content='{"ok":true}'):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})


def build(serve, **kwargs):
    def forbidden(request):
        pytest.fail("Listingo reached another upstream")
    return create_app(replace(CONFIG, **kwargs), workbuddy_transport=httpx.MockTransport(serve),
                      transport=httpx.MockTransport(forbidden), trae_transport=httpx.MockTransport(forbidden))


@pytest.mark.parametrize("token", ["other", "admin", "general-wb", "paid", "restricted", ""])
def test_secrets_must_not_overlap(token):
    with pytest.raises(ValueError):
        replace(CONFIG, listingo_api_keys=(token,))


def test_authorization():
    with TestClient(build(lambda _: pytest.fail("no dispatch"))) as client:
        assert client.post(PATH, headers=AUTH, json={**BODY, "model": "unknown"}).status_code == 403
        assert [d["id"] for d in client.get("/v1/models", headers=AUTH).json()["data"]] == [BODY["model"]]
        assert client.get("/admin/capacity", headers=AUTH).status_code == 401
        for item in client.get("/v1/models", headers=NORMAL).json()["data"]:
            if item["id"] != BODY["model"]:
                r = client.post(PATH, headers=AUTH, json={**BODY, "model": item["id"]})
                assert r.status_code == 403 and r.json()["error"]["code"] == "model_not_allowed"
        report = client.get("/admin/capacity", headers=ADMIN)
        assert report.json()["channels"]["listingo"]["paid_fallbacks"] == 0
        assert "general-wb" not in report.text and "restricted" not in report.text


def test_missing_key_never_borrows_general():
    with TestClient(build(lambda _: ok(), listingo_workbuddy_key="")) as c:
        assert c.post(PATH, headers=AUTH, json=BODY).status_code == 503
        assert c.post(PATH, headers=NORMAL, json=BODY).status_code == 200


def test_isolation_and_request_id():
    ids = []
    def serve(req):
        assert req.headers["Authorization"] == "Bearer restricted"
        ids.append(req.headers["X-Request-ID"])
        return ok()
    with TestClient(build(serve)) as c:
        for hdr, body, reuse in [
            ({**AUTH, "X-Request-ID": "case-1"}, BODY, False),
            ({**AUTH, "X-Request-ID": "case-2"}, BODY, True),
            ({**AUTH, "X-Tenant-ID": "t2"}, BODY, False),
            ({**AUTH, "Authorization": "Bearer two"}, BODY, False),
            (AUTH, visual(), False), (AUTH, visual("2345"), False),
            (AUTH, {**BODY, "response_format": {"type": "json_object"}}, False),
            ({"Authorization": "Bearer one"}, BODY, False),
            ({"Authorization": "Bearer one", "X-Request-ID": "bad header"}, BODY, False),
        ]:
            r = c.post(PATH, headers=hdr, json=body)
            assert r.headers["X-Gateway-Reused"] == str(reuse).lower()
            assert r.headers["X-Gateway-JSON-Repair"] == "none"
            assert r.headers["X-Request-ID"] == ("case-2" if reuse else ids[-1])
        assert ids[0] == "case-1" and ids[-1] != "bad header" and len(ids) == 8
        item = c.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo"]
        assert item["last_hour"]["cached"] == 1 and item["last_hour"]["executions"] == 8


@pytest.mark.parametrize("status,upstream,http,code,retry", [
    (503, "upstream_busy", 503, "workbuddy_busy", "5"),
    (429, "rate_limit_exceeded", 429, "workbuddy_rate_limited", "30"),
    (429, "key_quota_exceeded", 429, "workbuddy_quota_exhausted", None),
    (403, "key_expired", 502, "workbuddy_auth_error", None),
    (503, "no_healthy_account", 503, "workbuddy_no_available_account", None),
    (400, "model_unavailable", 503, "workbuddy_model_unavailable", None),
    (400, "content_blocked", 422, "upstream_content_filtered", None),
    (504, "timeout", 504, "workbuddy_timeout", None),
])
def test_failures_never_fall_back(status, upstream, http, code, retry):
    def serve(req):
        if req.headers["Authorization"] == "Bearer general-wb":
            return ok()
        return httpx.Response(status, json={"error": {"code": upstream, "message": "private"}})
    with TestClient(build(serve)) as c:
        r = c.post(PATH, headers=AUTH, json=BODY)
        assert r.status_code == http and r.json()["error"]["code"] == code
        assert "private" not in r.text
        if retry:
            assert r.headers["Retry-After"] == retry
        assert c.post(PATH, headers=NORMAL, json=BODY).status_code == 200
        state = c.get("/admin/capacity", headers=ADMIN).json()["channels"]
        assert state["workbuddy"]["circuit"] == "closed"
        assert state["listingo"]["in_flight"] == 0
        if upstream == "model_unavailable":
            assert state["listingo"]["vision_available"] > 0


def test_retry_without_cached_failure():
    responses = iter([httpx.Response(429, headers={"retry-after": "7"}), ok("broken"), ok()])
    body = {**BODY, "response_format": {"type": "json_object"}}
    with TestClient(build(lambda _: next(responses))) as c:
        assert c.post(PATH, headers=AUTH, json=body).headers["Retry-After"] == "7"
        assert c.post(PATH, headers=AUTH, json=body).json()["error"]["code"] == "invalid_json"
        assert c.post(PATH, headers=AUTH, json=body).status_code == 200


def test_no_vision():
    with TestClient(build(lambda _: pytest.fail(), workbuddy_supports_vision=False)) as c:
        assert c.post(PATH, headers=AUTH, json=visual()).json()["error"]["code"] == "workbuddy_vision_unsupported"


@pytest.mark.parametrize("limit", [2, 4, 6, 8, 12])
def test_full_merge_and_shared_slots(limit):
    async def scenario():
        ready, release = asyncio.Event(), asyncio.Event()
        entered = 0

        async def serve(req):
            nonlocal entered
            entered += 1
            if entered == limit:
                ready.set()
            await release.wait()
            return ok()
        app = build(serve, listingo_concurrency=limit, workbuddy_concurrency=limit)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
                jobs = [asyncio.create_task(c.post(PATH, json=BODY, headers={**AUTH, "X-Tenant-ID": str(i)}))
                        for i in range(limit)]
                await asyncio.wait_for(ready.wait(), 3)
                duplicate = asyncio.create_task(c.post(PATH, json=BODY, headers={**AUTH, "X-Tenant-ID": "0"}))
                for hdr in (AUTH, NORMAL):
                    payload = visual() if hdr == AUTH else BODY
                    if hdr == AUTH:
                        payload["messages"][0]["content"][0]["image_url"]["url"] = "bad-image"
                    r = await asyncio.wait_for(c.post(PATH, json=payload, headers=hdr), 1)
                    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
                item = (await c.get("/admin/capacity", headers=ADMIN)).json()["channels"]["listingo"]
                assert item["available"] == 0 and item["in_flight"] == limit
                release.set()
                replies = await asyncio.gather(*jobs, duplicate)
                assert all(r.status_code == 200 for r in replies)
                assert entered == limit and replies[-1].headers["X-Gateway-Reused"] == "true"
                assert app.state.router.workbuddy.running == app.state.router.listingo.running == 0
    asyncio.run(scenario())


def test_cancel_timeout_and_half_open():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        async def serve(req):
            started.set()
            await release.wait()
            return ok()
        app = build(serve, workbuddy_timeout=.1, workbuddy_failure_threshold=1)
        async with app.router.lifespan_context(app):
            router = app.state.router
            from app.schemas import ChatRequest
            task = asyncio.create_task(router.complete_listingo(ChatRequest.model_validate(BODY), float("inf")))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not router.listingo.running and not router.workbuddy.running
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
                assert (await c.post(PATH, json=BODY, headers=AUTH)).status_code == 504
                assert router.listingo.circuit.state == "open"
                await asyncio.sleep(.06)
                assert router.listingo.available == 1
                release.set()
                assert (await c.post(PATH, json=BODY, headers=AUTH)).status_code == 200
                assert router.listingo.available == 2
    asyncio.run(scenario())


def test_minute_rotation():
    stamp = 0
    metrics = Capacity(lambda: stamp)
    with metrics.attempt("workbuddy"):
        pass
    stamp = 3540
    metrics.count("workbuddy", "busy")
    assert metrics.snapshot("workbuddy")["last_hour"]["success_rate"] == 1
    stamp = 3600
    assert metrics.snapshot("workbuddy")["last_hour"]["executions"] == 0
    assert metrics.snapshot("workbuddy")["last_hour"]["busy"] == 1


def test_shared_transport_circuit_reopens_after_success():
    calls = 0

    def serve(req):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise httpx.ConnectError("offline")
        return ok()

    with TestClient(build(serve, workbuddy_failure_threshold=2, workbuddy_cooldown=60)) as c:
        for headers in (AUTH, NORMAL):
            assert c.post(PATH, json=BODY, headers=headers).status_code == 502
        for headers in (AUTH, NORMAL):
            response = c.post(PATH, json={**BODY, "temperature": 0}, headers=headers)
            assert response.json()["error"]["code"] == "workbuddy_circuit_open"
        assert calls == 2
        router = c.app.state.router
        router.transport_circuit.open_until = 0
        assert c.post(PATH, json=BODY, headers=AUTH).status_code == 200
        assert router.transport_circuit.state == "closed"


def test_late_reply_does_not_reset_quota():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def serve(req):
            if not started.is_set():
                started.set()
                await release.wait()
                return ok()
            return httpx.Response(429, headers={"Retry-After": "70"}, json={"error": {"code": "key_quota_exceeded"}})

        app = build(serve)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
                initial = asyncio.create_task(c.post(PATH, headers=AUTH, json=BODY))
                await asyncio.wait_for(started.wait(), 1)
                other = {**BODY, "temperature": 1}
                assert (await c.post(PATH, headers=AUTH, json=other)).status_code == 429
                release.set()
                assert (await initial).status_code == 200
                assert (await c.post(PATH, headers=AUTH, json=other)).status_code == 429
                assert app.state.router.listingo.circuit.state == "open"
    asyncio.run(scenario())


def test_dedicated_cap_below_physical():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def serve(req):
            if req.headers["Authorization"] == "Bearer restricted":
                started.set()
                await release.wait()
            return ok()

        app = build(serve, listingo_concurrency=1)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
                task = asyncio.create_task(c.post(PATH, headers=AUTH, json=BODY))
                await asyncio.wait_for(started.wait(), 1)
                assert (await c.post(PATH, headers=AUTH, json=visual())).status_code == 503
                assert (await c.post(PATH, headers=NORMAL, json=BODY)).status_code == 200
                release.set()
                assert (await task).status_code == 200
    asyncio.run(scenario())


def test_alert_dedup_and_quota(tmp_path):
    store = Store(tmp_path / "monitor.db")
    sent = []
    env = {"WORKBUDDY_BASE_URL": "http://test", "LISTINGO_WORKBUDDY_API_KEY": "restricted"}
    m = Monitor(store, None, env)
    m.deliver = lambda card: sent.append(card) or True
    store.record("wb", "ok")
    for _ in range(2):
        store.record("listingo", "workbuddy_no_available_account")
    m.events()
    assert len(sent) == 1
    store.record("listingo", "ok")
    m.events()
    assert len(sent) == 2
    assert store.stats(now().date().isoformat())["wb"] == [1, 1]
    usage = dict(requests=2, tokens=30, credits=1)
    key = dict(secret="restricted", groups=["g"], enabled=True, daily_limit={"requests": 10},
               total_limit={"credits": 5}, used=usage, today=usage)
    m.api = lambda path: {"keys": [key], "accounts": [{"groups": ["g"], "credits": 99}]}
    m.listingo_quota(now())
    with TestClient(build(lambda _: ok(), monitor_db=str(store.path))) as c:
        r = c.get("/admin/capacity", headers=ADMIN)
        quota = r.json()["channels"]["listingo"]["quota"]
        assert quota["balance"] == 99 and quota["daily"]["requests"]["remaining"] == 8
        assert "restricted" not in json.dumps(quota)
        key["today"] = dict(requests=10, credits=1, tokens=30)
        m.listingo_quota(now())
        channel = c.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo"]
        assert channel["available"] == 0 and channel["quota"]["blocked"]
        m.api = lambda path: {}
        m.listingo_quota(now())
        unknown = c.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo"]["quota"]
        assert unknown["known"] is False and unknown["balance"] is None and unknown["updated_at"]


def test_gateway_monitor_dispatch_records(tmp_path):
    path = tmp_path / "monitor.db"
    with TestClient(build(lambda _: ok(), monitor_db=str(path))) as c:
        for model in ("doubao-official-only", "doubao-official-only", BODY["model"], BODY["model"]):
            c.post(PATH, json={**BODY, "model": model}, headers=AUTH)
    store = Store(path)
    m = Monitor(store, None, {"WORKBUDDY_BASE_URL": "http://test"})
    cards = []
    m.deliver = lambda card: cards.append(card) or True
    m.events()
    assert len(cards) == 1
    assert store.stats(now().date().isoformat()) == {"wb": [1, 1], "gateway": [1, 1], "fallback": 0, "images": 0}


def test_dedicated_json_repair_and_limits():
    with TestClient(build(lambda _: ok('{"caption":"新品"收纳盒"上市"}'))) as c:
        data = visual()
        data["messages"][0]["content"] *= 9
        assert c.post(PATH, json=data, headers=AUTH).status_code == 413
        r = c.post(PATH, json={**BODY, "response_format": {"type": "json_object"}}, headers=AUTH)
        assert r.headers["X-Gateway-JSON-Repair"] == "json_repair"
        assert json.loads(r.json()["choices"][0]["message"]["content"])["caption"] == '新品"收纳盒"上市'
        channel = c.get("/admin/capacity", headers=ADMIN).json()["channels"]["listingo"]
        assert channel["last_hour"]["json_repairs"] == 1 and channel["available"] == 2
