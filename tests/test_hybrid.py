import asyncio
import json
from dataclasses import replace
from time import monotonic

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.errors import GatewayError, InvalidJSON, UpstreamError
from app.main import create_app
from app.media import PreparedImage
from app.router import GatewayRouter
from app.sanitizer import clean_with_repair
from app.schemas import ChatRequest
from app.upstreams.base import UpstreamReply
from app.upstreams.l1_trae_http import TraeUpstream

SETTINGS = Settings(
    ("client",), "admin", trae_enabled=True, trae_url="http://trae:8791/v1/chat/completions/",
    trae_key="sidecar-test", trae_model="actual-cn-model", l2_key="ark-test", l2_model="ark",
)
AUTH = {"Authorization": "Bearer client"}
ADMIN = {"Authorization": "Bearer admin"}
PATH = "/v1/chat/completions"
PAYLOAD = {"model": "doubao-gateway", "messages": [{"role": "system", "content": "Keep this role"},
                                                   {"role": "user", "content": "Give JSON"}],
           "response_format": {"type": "json_object"}}


def completion(content="OK", finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"total_tokens": 4, "prompt_tokens": True}}


def test_trae_sse_probe_auth_payload_and_repair():
    calls = []

    def handle(request):
        calls.append(request.method)
        assert request.url.params["realm"] == "cn"
        assert request.headers["authorization"] == "Bearer sidecar-test"
        if request.method == "GET":
            assert request.url.path == "/v1/models"
            return httpx.Response(200, json={"data": [{"id": "actual-cn-model"}]})
        assert request.url.path == PATH
        body = json.loads(request.content)
        assert body["model"] == "actual-cn-model"
        assert body["stream"] is True
        if len(body["messages"]) == 1:
            return httpx.Response(200, json=completion())
        assert "response_format" not in body
        assert body["messages"][0] == PAYLOAD["messages"][0]
        assert body["messages"][1] == PAYLOAD["messages"][1]
        assert "one valid JSON object" in body["messages"][-1]["content"]
        events = [
            {"choices": [{"delta": {"reasoning_content": "hidden", "content": '{"text":"Show '}}]},
            {"choices": [{"delta": {"content": '"blue mug" closely"}'}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"total_tokens": 12}},
        ]
        stream = ": heartbeat\r\n\r\n" + "".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events)
        return httpx.Response(200, text=stream + "data: [DONE]\r\n\r\n",
                              headers={"content-type": "text/event-stream; charset=utf-8"})

    with TestClient(create_app(SETTINGS, trae_transport=httpx.MockTransport(handle))) as client:
        assert client.post("/admin/trae/probe", headers=AUTH).status_code == 401
        assert client.post("/admin/trae/probe", headers=ADMIN).status_code == 200
        response = client.post(PATH, headers=AUTH, json=PAYLOAD)
        assert response.status_code == 200
        assert response.headers["X-Gateway-Upstream"] == "l1_trae"
        assert response.headers["X-Gateway-JSON-Repair"] == "json_repair"
        assert json.loads(response.json()["choices"][0]["message"]["content"]) == {"text": 'Show "blue mug" closely'}
        assert response.json()["usage"] == {"total_tokens": 12}
        assert client.get("/status", headers=ADMIN).json()["trae"]["json_repairs"] == 1
        assert calls == ["GET", "POST", "POST"]


def test_native_json_and_prepared_image_forwarding():
    def handle(request):
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        assert body["messages"][1]["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,anBlZw=="
        return httpx.Response(200, json=completion('{"ok":true}'))

    async def scenario():
        request = ChatRequest.model_validate({**PAYLOAD, "messages": [PAYLOAD["messages"][0], {
            "role": "user", "content": [{"type": "text", "text": "read"},
                                        {"type": "image_url", "image_url": {"url": "original"}}],
        }]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            adapter = TraeUpstream(replace(SETTINGS, trae_native_json=True), client)
            reply = await adapter.complete(request, (PreparedImage(1, 1, b"jpeg"),))
        assert reply.content == '{"ok":true}'
        assert reply.usage == {"total_tokens": 4}
    asyncio.run(scenario())


def test_direct_trae_vision_gate_never_sends_images_to_another_upstream():
    async def scenario():
        web, ark, trae = Stub(), Stub(), Stub()
        router = GatewayRouter(replace(SETTINGS, l1_enabled=True, l2_fallback_enabled=True), ark, web, trae)
        direct = ChatRequest.model_validate({**PAYLOAD, "model": "doubao-trae-only"})
        with pytest.raises(GatewayError) as caught:
            await router.complete(direct, (PreparedImage(0, 0, b"image"),), monotonic() + 210)
        assert caught.value.code == "trae_vision_unsupported"
        assert (trae.calls, web.calls, ark.calls) == (0, 0, 0)
    asyncio.run(scenario())


@pytest.mark.parametrize(("response", "code"), [
    (httpx.Response(401), "trae_auth_error"),
    (httpx.Response(429), "trae_rate_limited"),
    (httpx.Response(400), "trae_request_rejected"),
    (httpx.Response(502, json={"error": {"type": "upstream_error", "code": 502,
                                       "message": "solo error 4011: Please wait and try again later."}}),
     "trae_rate_limited"),
    (httpx.Response(502, json={"error": {"type": "upstream_error", "code": 502,
                                       "message": "Trae SOLO upstream failed: solo error 4011: Please wait."}}),
     "trae_rate_limited"),
    (httpx.Response(502, json={"error": {"type": "upstream_error", "code": 502,
                                       "message": "solo error 5001: unavailable"}}), "trae_unavailable"),
    (httpx.Response(422, json={"error": {"code": "content_filter"}}), "upstream_content_filtered"),
    (httpx.Response(200, text='data: {"error":{"code":"insufficient_quota"}}\n\n',
                    headers={"content-type": "text/event-stream"}), "trae_rate_limited"),
    (httpx.Response(200, text='data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n',
                    headers={"content-type": "text/event-stream"}), "trae_invalid_response"),
    (httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1)), "trae_response_too_large"),
])
def test_trae_rejects_failed_or_incomplete_response(response, code):
    with TestClient(create_app(SETTINGS, trae_transport=httpx.MockTransport(lambda _: response))) as client:
        result = client.post(PATH, headers=AUTH, json={**PAYLOAD, "model": "doubao-trae-only"})
        assert result.json()["error"]["code"] == code


class Stub:
    def __init__(self, content='{"ok":true}'):
        self.content = content
        self.calls = 0

    async def complete(self, request, images=()):
        self.calls += 1
        if isinstance(self.content, GatewayError):
            raise self.content
        return UpstreamReply(self.content)


@pytest.mark.parametrize(("policy", "vision", "image", "expected"), [
    ("split_by_modality", True, False, "l1_trae"),
    ("split_by_modality", True, True, "l1_web"),
    ("trae_first", True, True, "l1_trae"),
    ("trae_first", False, True, "l1_web"),
    ("web_first", True, False, "l1_web"),
])
def test_modality_and_priority(policy, vision, image, expected):
    router = GatewayRouter(replace(SETTINGS, routing_policy=policy, trae_supports_vision=vision, l1_enabled=True),
                           Stub(), Stub(), Stub())
    images = (PreparedImage(0, 0, b"image"),) if image else ()
    result = asyncio.run(router.complete(ChatRequest.model_validate(PAYLOAD), images, monotonic() + 210))
    assert result.upstream == expected


def test_hybrid_fallback_circuits_and_paid_deduplication():
    calls = {"trae": 0, "ark": 0}
    web = Stub('{"partial":')

    def trae(_):
        calls["trae"] += 1
        return httpx.Response(503)

    def ark(_):
        calls["ark"] += 1
        return httpx.Response(200, json=completion('{"paid":true}'))

    settings = replace(SETTINGS, l1_enabled=True, l2_fallback_enabled=True)
    with TestClient(create_app(settings, l1=web, transport=httpx.MockTransport(ark),
                               trae_transport=httpx.MockTransport(trae))) as client:
        for n in range(4):
            payload = {**PAYLOAD, "messages": [{"role": "user", "content": str(n)}]}
            response = client.post(PATH, headers=AUTH, json=payload)
            assert response.headers["X-Gateway-Upstream"] == "l2_official"
            assert response.headers["X-Gateway-Fallback-Reason"] == ("trae_unavailable" if n < 3 else "trae_circuit_open")
            assert client.post(PATH, headers=AUTH, json=payload).headers["X-Gateway-Reused"] == "true"
        status = client.get("/status", headers=ADMIN).json()
        assert status["trae"]["state"] == "open"
        assert status["l1_state"] == "closed"
    assert calls == {"trae": 3, "ark": 4}
    assert web.calls == 4


def test_invalid_trae_json_and_terminal_filter():
    async def scenario():
        web, ark, trae = Stub(), Stub(), Stub('{"partial":')
        router = GatewayRouter(replace(SETTINGS, l1_enabled=True, l2_fallback_enabled=True), ark, web, trae)
        request = ChatRequest.model_validate(PAYLOAD)
        result = await router.complete(request, (), monotonic() + 210)
        assert (result.upstream, result.reason) == ("l1_web", "invalid_json")
        assert router.trae.circuit.failures == 0
        assert router.status()["trae"]["invalid_json"] == 1
        trae.content = UpstreamError(422, "upstream_content_filtered", "Filtered")
        with pytest.raises(GatewayError, match="Filtered"):
            await router.complete(request, (), monotonic() + 210)
        assert (web.calls, ark.calls) == (1, 0)
    asyncio.run(scenario())


def test_trae_timeout_leaves_budget_and_half_open_reservation_releases_on_cancel():
    class WaitingTrae:
        async def complete(self, request, images):
            started.set()
            await asyncio.Event().wait()

    async def scenario():
        nonlocal started
        started = asyncio.Event()
        settings = replace(SETTINGS, trae_timeout=0.8, l1_timeout=0.2, l1_enabled=True)
        router = GatewayRouter(settings, Stub(), Stub(), WaitingTrae())
        chat = ChatRequest.model_validate(PAYLOAD)
        result = await router.complete(chat, (), monotonic() + 0.5)
        assert (result.upstream, result.reason) == ("l1_web", "trae_timeout")
        assert started.is_set()
        started.clear()
        router.trae.circuit.open_until = monotonic() - 1
        direct = chat.model_copy(update={"model": "doubao-trae-only"})
        running = asyncio.create_task(router.complete(direct, (), monotonic() + 1))
        await asyncio.wait_for(started.wait(), 1)
        assert router.trae.available == 0
        assert (await router.complete(chat, (), monotonic() + 1)).reason == "trae_busy"
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert router.trae.running == 0
        assert router.trae.available == 1
    started = None
    asyncio.run(scenario())


def test_quote_repair_preserves_chinese_existing_escapes_and_nested_data():
    raw = r'{"text":"展示"低噪"效果，已转义 \"A\" 和 \\","items":[{"name":"Size "M" fits"}],"rate":1e+02}'
    fixed, kind = clean_with_repair(raw, True)
    assert kind == "json_repair"
    assert json.loads(fixed) == {
        "text": '展示"低噪"效果，已转义 "A" 和 \\', "items": [{"name": 'Size "M" fits'}], "rate": 100.0,
    }
    assert clean_with_repair(fixed, True) == (fixed, None)
    assert clean_with_repair(raw, False) == (raw, None)


@pytest.mark.parametrize("raw", [
    '{"text":"Show "blue" now"',
    '{"text":"Show "blue" now","x":}',
    '{"text":"Show "blue" now","x":1,"x":2}',
    '{"text":"Show "blue" now","x":NaN}',
    '{"text":"Show "blue" now"} {"x":2}',
    '{"text":"Show "blue" now","x":[1,]}',
])
def test_quote_repair_refuses_structural_edits(raw):
    with pytest.raises(InvalidJSON):
        clean_with_repair(raw, True)
