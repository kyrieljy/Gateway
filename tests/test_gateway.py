import asyncio
import base64
import io
import json
from dataclasses import replace
from pathlib import Path
from time import monotonic

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import ProfileConfig, Settings
from app.errors import GatewayError, NeedsLogin, RateLimited, SiteLimited, UpstreamError
from app.main import create_app
from app.media import prepare_images
from app.router import GatewayRouter
from app.schemas import ChatRequest
from app.sanitizer import clean_output
from app.upstreams.base import UpstreamReply
from app.upstreams.l1_doubao_web import repair_plan_captions

SETTINGS = Settings(("client-key",), "admin-key", l2_key="ark-key", l2_model="ark-test")
OFFICIAL_SETTINGS = replace(SETTINGS, l2_fallback_enabled=True)
AUTH = {"Authorization": "Bearer client-key"}
ADMIN = {"Authorization": "Bearer admin-key"}
PATH = "/v1/chat/completions"
TEXT = {"model": "doubao-gateway", "messages": [{"role": "user", "content": "Read this"}]}
OBJECT = {**TEXT, "response_format": {"type": "json_object"}}


def test_plan_caption_repair_preserves_inner_quotes_and_rejects_other_errors():
    reply = (
        '{"images":[{"copywriting_requirements":"标题:"Easy to grip"(carry icon)'
        '"Travel friendly","Side view""Top view"\\n浅色"}]}'
    )
    cleaned = clean_output(repair_plan_captions(reply), True)
    assert json.loads(cleaned)["images"][0]["copywriting_requirements"] == (
        '标题:"Easy to grip"(carry icon)"Travel friendly","Side view""Top view"\n浅色'
    )
    for malformed in (
        reply[:-2],
        reply.replace('"copywriting_requirements"', '"image_type"'),
        reply + ' {"alternative":true}',
        reply.replace('"Easy to grip"', '"Easy to grip", "another":'),
    ):
        assert repair_plan_captions(malformed) == malformed


def image_url(size=(64, 64)):
    source = io.BytesIO()
    Image.new("RGBA", size, (255, 0, 0, 0)).save(source, "PNG")
    return "data:image/png;base64," + base64.b64encode(source.getvalue()).decode("ascii")


def multimodal(*urls):
    parts = [{"type": "text", "text": "Read these"}]
    parts.extend({"type": "image_url", "image_url": {"url": url}} for url in urls)
    return {**OBJECT, "messages": [{"role": "user", "content": parts}]}


def ark_reply(content, finish_reason="stop"):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
    })


def test_ark_multimodal_and_response_headers():
    first, second = image_url(), image_url((100, 50))
    payload = multimodal(first, second)

    def ark(request):
        assert str(request.url) == SETTINGS.l2_url
        assert request.headers["Authorization"] == "Bearer ark-key"
        body = json.loads(request.content)
        assert body["model"] == "ark-test"
        assert body["messages"] == payload["messages"]
        assert body["thinking"] == {"type": "disabled"}
        return ark_reply('<think>hidden</think>答复如下\n```json\n{"passed":false,"data":{"brace":"}"}}\n```')

    with TestClient(create_app(OFFICIAL_SETTINGS, transport=httpx.MockTransport(ark))) as client:
        response = client.post(PATH, json={**payload, "model": "doubao-official-only"}, headers=AUTH)
        assert response.status_code == 200
        assert response.headers["X-Gateway-Upstream"] == "l2_official"
        assert response.headers["X-Gateway-Fallback-Reason"] == "none"
        assert response.headers["X-Request-ID"]
        assert int(response.headers["X-Gateway-Latency-Ms"]) >= 0
        assert response.json()["object"] == "chat.completion"
        assert response.json()["usage"]["total_tokens"] == 17
        assert json.loads(response.json()["choices"][0]["message"]["content"]) == {
            "passed": False, "data": {"brace": "}"},
        }
        assert client.get("/status", headers=ADMIN).json()["fallbacks"] == {}


def test_auth_catalog_and_payload_validation():
    with TestClient(create_app(SETTINGS)) as client:
        assert client.get("/health").json() == {
            "status": "ok", "l1_state": "disabled", "l2_configured": True,
        }
        assert client.get("/v1/models").status_code == 401
        assert client.get("/v1/models", headers=ADMIN).status_code == 401
        models = client.get("/v1/models", headers=AUTH).json()["data"]
        assert {model["id"] for model in models} == {
            "doubao-gateway", "doubao-web-only", "doubao-official-only", "doubao-trae-only", "doubao-workbuddy-only",
        }
        assert client.get("/status", headers=AUTH).status_code == 401
        assert client.post("/admin/circuit/reset", headers=AUTH).status_code == 401
        assert client.post("/admin/circuit/reset", headers=ADMIN).status_code == 503
        assert client.post(PATH, json=TEXT).status_code == 401
        assert client.post(PATH, json={**TEXT, "model": "unknown"}, headers=AUTH).status_code == 400
        response = client.post(PATH, json={**TEXT, "stream": True}, headers=AUTH)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "stream_unsupported"


@pytest.mark.parametrize("url", ["https://example.com/image.png", "data:image/png;base64,Xx==", "data:image/png;base64,!!!"])
def test_invalid_image(url):
    with TestClient(create_app(SETTINGS)) as client:
        response = client.post(PATH, json=multimodal(url), headers=AUTH)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_image"


def test_request_size_and_large_image(monkeypatch):
    request = ChatRequest.model_validate(multimodal(image_url((4000, 4000))))
    image, = prepare_images(request)
    with Image.open(io.BytesIO(image.jpeg)) as preview:
        assert preview.size == (1536, 1536)
        assert preview.getpixel((0, 0)) == (255, 255, 255)
    monkeypatch.setattr("app.main.MAX_BODY_BYTES", 4)
    with TestClient(create_app(SETTINGS)) as client:
        response = client.post(PATH, content=[b'{"a', b'":1}'], headers=AUTH)
        assert response.status_code == 413


@pytest.mark.parametrize(("payload", "finish"), [
    ('[{"nested":true}]', "stop"),
    ('{"first":1} {"second":2}', "stop"),
    ('{"truncated":{"inner":true}', "stop"),
    ('{"nan":NaN}', "stop"),
    ('{"key":1,"key":2}', "stop"),
    ('{"complete":true}', "length"),
])
def test_invalid_official_json(payload, finish):
    transport = httpx.MockTransport(lambda _: ark_reply(payload, finish))
    with TestClient(create_app(OFFICIAL_SETTINGS, transport=transport)) as client:
        response = client.post(PATH, json={**OBJECT, "model": "doubao-official-only"}, headers=AUTH)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_json"


def test_official_error_is_redacted_and_retryable_status_is_preserved():
    transport = httpx.MockTransport(lambda _: httpx.Response(429, text="private upstream diagnostics"))
    with TestClient(create_app(OFFICIAL_SETTINGS, transport=transport)) as client:
        response = client.post(PATH, json={**TEXT, "model": "doubao-official-only"}, headers=AUTH)
        assert response.status_code == 429
        assert "private" not in response.text


class Web:
    def __init__(self, complete, probe=None):
        self._complete = complete
        self._probe = probe
        self.closes = 0

    async def complete(self, request, images):
        return await self._complete()

    async def probe(self):
        if self._probe:
            await self._probe()

    async def close(self):
        self.closes += 1


class Official:
    def __init__(self, complete=None):
        self.calls = 0
        self._complete = complete

    async def complete(self, request):
        self.calls += 1
        if self._complete:
            return await self._complete()
        return UpstreamReply('{"upstream":"ark"}')


async def route(router, payload=OBJECT):
    request = ChatRequest.model_validate(payload)
    return await router.complete(request, (), monotonic() + router.settings.total_timeout)


@pytest.mark.parametrize("half_open", [False, True])
def test_capacity_and_half_open_probe_limit(half_open):
    async def scenario():
        started = asyncio.Queue()
        release = asyncio.Event()

        async def web():
            started.put_nowait(True)
            await release.wait()
            return UpstreamReply('{"upstream":"web"}')

        official = Official()
        router = GatewayRouter(replace(OFFICIAL_SETTINGS, l1_enabled=True, l1_slots=2), official, Web(web))
        if half_open:
            circuit = router.profiles["default"].circuit
            circuit.clock = lambda: 1000
            circuit.open_until = 999
        count = 1 if half_open else 2
        work = [asyncio.create_task(route(router)) for _ in range(count)]
        for _ in range(count):
            await asyncio.wait_for(started.get(), 1)
        assert router.status()["l1_running_slots"] == count
        assert router.status()["l1_available_slots"] == 0
        fallback = await route(router)
        assert (fallback.upstream, fallback.reason) == ("l2_official", "l1_busy")
        release.set()
        assert all(result.upstream == "l1_web" for result in await asyncio.gather(*work))
        assert router.status()["l1_state"] == "closed"
        assert official.calls == 1

    asyncio.run(scenario())


def test_timeout_releases_slot_without_resubmission():
    async def scenario():
        web_calls = 0

        async def web():
            nonlocal web_calls
            web_calls += 1
            if web_calls == 1:
                await asyncio.Event().wait()
            return UpstreamReply('{"web":true}')

        settings = replace(SETTINGS, l1_enabled=True, l1_timeout=0.03, total_timeout=0.8)
        official = Official()
        router = GatewayRouter(settings, official, Web(web))
        with pytest.raises(GatewayError) as error:
            await route(router)
        assert error.value.code == "l1_timeout"
        assert not router.status()["l1_busy"]
        assert (await route(router)).upstream == "l1_web"
        assert official.calls == 0

    asyncio.run(scenario())


def test_browser_failures_open_circuit_then_recover():
    async def scenario():
        async def invalid():
            raise UpstreamError(502, "l1_browser_error", "Browser interaction failed")

        official = Official()
        router = GatewayRouter(replace(SETTINGS, l1_enabled=True), official, Web(invalid))
        for code in ("l1_browser_error", "l1_browser_error", "l1_unavailable"):
            with pytest.raises(GatewayError) as error:
                await route(router)
            assert error.value.code == code
        assert router.status()["l1_state"] == "open"
        assert official.calls == 0
        await router.reset()
        assert router.status()["l1_state"] == "closed"

    asyncio.run(scenario())


def test_invalid_json_does_not_pause_other_work():
    async def scenario():
        async def invalid():
            return UpstreamReply("truncated JSON")

        web = Web(invalid)
        router = GatewayRouter(replace(SETTINGS, l1_enabled=True), Official(), web)
        for _ in range(3):
            with pytest.raises(GatewayError) as error:
                await route(router)
            assert error.value.code == "invalid_json"
        assert router.status()["l1_available_slots"] == 1

    asyncio.run(scenario())


def test_web_only_login_failure_does_not_switch_upstream():
    async def scenario():
        async def web():
            raise NeedsLogin()

        official = Official()
        router = GatewayRouter(replace(OFFICIAL_SETTINGS, l1_enabled=True), official, Web(web, web))
        with pytest.raises(NeedsLogin):
            await route(router, {**OBJECT, "model": "doubao-web-only"})
        assert router.status()["l1_state"] == "needs_login"
        with pytest.raises(GatewayError) as error:
            await route(router, {**TEXT, "model": "doubao-web-only"})
        assert error.value.code == "needs_login"
        assert official.calls == 0
        with pytest.raises(NeedsLogin):
            await router.reset()
        assert router.status()["l1_state"] == "needs_login"

    asyncio.run(scenario())


def test_distinct_profiles_pause_recover_and_preserve_concurrent_login_failure(tmp_path):
    async def scenario():
        first_started = asyncio.Event()
        finish_first = asyncio.Event()
        count = 0

        async def unstable():
            nonlocal count
            count += 1
            if count == 1:
                first_started.set()
                await finish_first.wait()
                return UpstreamReply('{"profile":"alpha"}')
            raise NeedsLogin()

        async def healthy():
            return UpstreamReply('{"profile":"beta"}')

        profiles = (ProfileConfig("alpha", tmp_path / "a", 2), ProfileConfig("beta", tmp_path / "b"))
        web = Web(unstable)
        router = GatewayRouter(replace(SETTINGS, l1_enabled=True, l1_profiles=profiles),
                               Official(), {"alpha": web, "beta": Web(healthy)})
        first = asyncio.create_task(route(router))
        await asyncio.wait_for(first_started.wait(), 1)
        assert (await route(router)).profile_id == "beta"
        with pytest.raises(NeedsLogin):
            await route(router)
        finish_first.set()
        assert (await first).profile_id == "alpha"
        assert router.status()["profiles"][0]["state"] == "needs_login"
        assert (await route(router)).profile_id == "beta"
        await router.pause("alpha")
        assert web.closes == 1
        await router.reset("alpha")
        assert router.status()["l1_available_slots"] == 3

    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", [False, True])
def test_site_limit_routes_to_explicitly_enabled_l2(enabled):
    async def scenario():
        async def blocked():
            raise SiteLimited()

        settings = replace(SETTINGS, l1_enabled=True, l2_fallback_enabled=enabled)
        official = Official()
        router = GatewayRouter(settings, official, Web(blocked))
        if enabled:
            for _ in range(2):
                result = await route(router)
                assert (result.upstream, result.reason) == ("l2_official", "l1_site_limited")
        else:
            for _ in range(2):
                with pytest.raises(SiteLimited):
                    await route(router)
            with pytest.raises(GatewayError, match="Official upstream"):
                await route(router, {**OBJECT, "model": "doubao-official-only"})
        assert official.calls == 2 * int(enabled)
        assert router.status()["l1_available_slots"] == 0
        await router.reset(site=True)
        assert router.status()["l1_state"] == "closed"

    asyncio.run(scenario())


def test_cancellation_releases_slot_without_another_submission():
    async def scenario():
        started = asyncio.Event()

        async def web():
            started.set()
            await asyncio.Event().wait()

        router = GatewayRouter(replace(SETTINGS, l1_enabled=True), Official(), Web(web))
        pending = asyncio.create_task(route(router))
        await asyncio.wait_for(started.wait(), 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert router.status()["l1_available_slots"] == 1
        assert router.l2.calls == 0

    asyncio.run(scenario())


def test_config_rejects_duplicate_ids_and_resolved_directories(tmp_path):
    a = ProfileConfig("one", tmp_path / "one")
    with pytest.raises(ValueError, match="IDs must be unique"):
        replace(SETTINGS, l1_profiles=(a, ProfileConfig("ONE", tmp_path / "two")))
    with pytest.raises(ValueError, match="directories must be unique"):
        replace(SETTINGS, l1_profiles=(a, ProfileConfig("two", tmp_path / "spare" / ".." / "one")))


def test_account_rate_limit_pauses_only_that_profile_until_manual_probe(tmp_path):
    async def scenario():
        async def limited():
            raise RateLimited()

        async def healthy():
            return UpstreamReply('{"ok":true}')

        profiles = (ProfileConfig("alpha", tmp_path / "a"), ProfileConfig("beta", tmp_path / "b"))
        settings = replace(SETTINGS, l1_enabled=True, l1_profiles=profiles)
        downstream = Official()
        router = GatewayRouter(settings, downstream, {"alpha": Web(limited), "beta": Web(healthy)})
        with pytest.raises(RateLimited):
            await route(router)
        assert router.status()["profiles"][0]["state"] == "rate_limited"
        assert (await route(router)).profile_id == "beta"
        with pytest.raises(GatewayError) as error:
            await router.reset("alpha")
        assert error.value.status == 429 and error.value.retry_after > 0
        profile = router.profiles["alpha"]
        profile.circuit.open_until = profile.circuit.clock() - 1
        assert (await route(router)).profile_id == "beta"
        await router.reset("alpha")
        assert router.status()["l1_available_slots"] == 2
        assert downstream.calls == 0

    asyncio.run(scenario())


def test_identical_requests_share_result_without_restarting_browser():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def web():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return UpstreamReply("OK")

        settings = replace(SETTINGS, l1_enabled=True)
        app = create_app(settings, l1=Web(web))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://app") as client:
                first = asyncio.create_task(client.post(PATH, headers=AUTH, json=TEXT))
                await asyncio.wait_for(started.wait(), 1)
                second = asyncio.create_task(client.post(PATH, headers=AUTH, json=TEXT))
                release.set()
                first_response, second_response = await asyncio.gather(first, second)
                third_response = await client.post(PATH, headers=AUTH, json=TEXT)
                assert all(response.status_code == 200 for response in (first_response, second_response, third_response))
                assert first_response.headers["X-Gateway-Reused"] == "false"
                assert second_response.headers["X-Gateway-Reused"] == "true"
                assert third_response.headers["X-Gateway-Reused"] == "true"
                assert calls == 1

    asyncio.run(scenario())


def test_repeated_timed_out_request_does_not_submit_to_browser_again():
    async def scenario():
        calls = 0

        async def web():
            nonlocal calls
            calls += 1
            await asyncio.Event().wait()

        settings = replace(SETTINGS, l1_enabled=True, l2_key="", l2_model="", l1_timeout=0.02)
        app = create_app(settings, l1=Web(web))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://app") as client:
                for _ in range(3):
                    response = await client.post(PATH, headers=AUTH, json=TEXT)
                    assert response.status_code == 504
                    assert response.json()["error"]["code"] == "l1_timeout"
                assert calls == 1

                another = {**TEXT, "messages": [{"role": "user", "content": "A distinct request"}]}
                await client.post(PATH, headers=AUTH, json=another)
                assert calls == 2

    asyncio.run(scenario())
