import asyncio
import json
from dataclasses import replace
from time import monotonic

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.media import PreparedImage
from app.router import GatewayRouter
from app.schemas import ChatRequest
from app.upstreams.base import UpstreamReply
from app.upstreams.l1_workbuddy_http import WorkBuddyUpstream

SETTINGS = Settings(
    ("test-client",), "test-admin", workbuddy_enabled=True, workbuddy_key="trial-key",
    workbuddy_model="text-model", workbuddy_vision_model="vision-model",
)
AUTH = {"Authorization": "Bearer test-client"}
ADMIN = {"Authorization": "Bearer test-admin"}
PATH = "/v1/chat/completions"
DOUBAOS = {"model": "doubao-gateway", "messages": [{"role": "user", "content": "OK?"}]}


def sse(*events):
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content="".join(f"data: {json.dumps(event)}\r\n\r\n" for event in events) + "data: [DONE]\r\n\r\n",
    )


def complete_json(content="OK"):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"total_tokens": 5},
    })


def test_workbuddy_probe_and_sse_share_the_normal_route():
    def serve(request):
        assert request.headers["Authorization"] == "Bearer trial-key"
        assert not request.url.query
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "cn:text-model"}]})
        assert request.url.path == PATH
        body = json.loads(request.content)
        assert body["model"] == "cn:text-model" and body["stream"] is True
        return sse({"choices": [{"delta": {"reasoning_content": "private"}}]},
                   {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]},
                   {"choices": [], "usage": {"total_tokens": 6}})

    with TestClient(create_app(SETTINGS, workbuddy_transport=httpx.MockTransport(serve))) as client:
        assert client.post("/admin/workbuddy/probe", headers=AUTH).status_code == 401
        assert client.post("/admin/workbuddy/probe", headers=ADMIN).status_code == 200
        result = client.post(PATH, headers=AUTH, json=DOUBAOS)
        assert result.headers["X-Gateway-Upstream"] == "l1_workbuddy"
        assert result.json()["choices"][0]["message"]["content"] == "OK"
        assert result.json()["usage"]["total_tokens"] == 6


def test_workbuddy_image_model_and_json_instruction_keep_the_image_turn():
    def serve(request):
        body = json.loads(request.content)
        assert body["model"] == "cn:vision-model"
        assert "response_format" not in body
        assert len(body["messages"]) == 2 and body["messages"][0]["role"] == "system"
        parts = body["messages"][1]["content"]
        assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,anBlZw=="
        assert "exactly one valid JSON object" in parts[2]["text"]
        return complete_json('{"ok":true}')

    async def scenario():
        request = ChatRequest.model_validate({
            "model": "doubao-workbuddy-only", "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": "Inspect the image"}, {"role": "user", "content": [
                {"type": "text", "text": "Describe this image"},
                {"type": "image_url", "image_url": {"url": "original"}},
            ]}],
        })
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            upstream = WorkBuddyUpstream(SETTINGS, client)
            answer = await upstream.complete(request, (PreparedImage(1, 1, b"jpeg"),))
            assert answer.content == '{"ok":true}' and answer.usage == {"total_tokens": 5}
    asyncio.run(scenario())


class SilentStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b': heartbeat\n\ndata: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
        await asyncio.Event().wait()


@pytest.mark.parametrize(("response", "code"), [
    (httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=SilentStream()),
     "workbuddy_first_content_timeout"),
    (httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                    content=b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'),
     "workbuddy_invalid_response"),
    (httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"code": "key_quota_exceeded"}}),
     "workbuddy_quota_exhausted"),
    (httpx.Response(403, json={"error": {"code": "model_not_allowed"}}), "workbuddy_auth_error"),
    (httpx.Response(400, json={"error": {"code": "model_unavailable"}}), "workbuddy_model_unavailable"),
    (httpx.Response(400, json={"error": {"type": "content_policy_rejected"}}), "upstream_content_filtered"),
])
def test_workbuddy_error_paths(response, code):
    settings = replace(SETTINGS, workbuddy_first_content_timeout=0.02)
    with TestClient(create_app(settings, workbuddy_transport=httpx.MockTransport(lambda _: response))) as client:
        result = client.post(PATH, headers=AUTH, json={**DOUBAOS, "model": "doubao-workbuddy-only"})
        assert result.json()["error"]["code"] == code
        if code == "workbuddy_quota_exhausted":
            assert result.headers["Retry-After"] == "120"


class Web:
    async def complete(self, request, images):
        return UpstreamReply("not a JSON object")


def test_workbuddy_route_falls_through_web_to_ark_and_replays_once():
    calls = {"workbuddy": 0, "ark": 0}

    def workbuddy(_):
        calls["workbuddy"] += 1
        return httpx.Response(503)

    def ark(_):
        calls["ark"] += 1
        return complete_json('{"ark":true}')

    settings = replace(SETTINGS, l1_enabled=True, l2_key="ark-key", l2_model="ark",
                       l2_fallback_enabled=True)
    app = create_app(settings, l1=Web(), transport=httpx.MockTransport(ark),
                     workbuddy_transport=httpx.MockTransport(workbuddy))
    with TestClient(app) as client:
        payload = {**DOUBAOS, "response_format": {"type": "json_object"}}
        for index in range(4):
            request = {**payload, "messages": [{"role": "user", "content": f"json {index}"}]}
            first = client.post(PATH, headers=AUTH, json=request)
            assert first.headers["X-Gateway-Upstream"] == "l2_official"
            reason = "workbuddy_unavailable" if index < 3 else "workbuddy_circuit_open"
            assert first.headers["X-Gateway-Fallback-Reason"] == reason
            assert client.post(PATH, headers=AUTH, json=request).headers["X-Gateway-Reused"] == "true"
        direct = client.post(PATH, headers=AUTH, json={**payload, "model": "doubao-workbuddy-only"})
        assert direct.json()["error"]["code"] == "workbuddy_circuit_open"
        status = client.get("/status", headers=ADMIN).json()
        assert status["workbuddy"]["state"] == "open" and status["trae"]["state"] == "disabled"
        assert status["l1_state"] == "closed"
    assert calls == {"workbuddy": 3, "ark": 4}


@pytest.mark.parametrize(("policy", "vision", "photos", "winner"), [
    ("split_by_modality", False, False, "l1_workbuddy"),
    ("split_by_modality", True, True, "l1_web"),
    ("workbuddy_first", True, True, "l1_workbuddy"),
    ("workbuddy_first", False, True, "l1_web"),
    ("trae_first", True, False, "l1_trae"),
    ("web_first", True, False, "l1_web"),
])
def test_workbuddy_policy_is_distinct_from_modality_split(policy, vision, photos, winner):
    async def check():
        settings = replace(SETTINGS, l1_enabled=True, routing_policy=policy, workbuddy_supports_vision=vision,
                           trae_enabled=True, trae_url="http://trae", trae_key="test", trae_model="trae-model")
        router = GatewayRouter(settings, None, Web(), Web(), Web())
        images = (PreparedImage(0, 0, b"jpeg"),) if photos else ()
        result = await router.complete(ChatRequest.model_validate(DOUBAOS), images, monotonic() + 210)
        assert result.upstream == winner
    asyncio.run(check())


def test_workbuddy_timeout_reserves_budget_and_disabled_ark_is_never_called():
    async def delayed(_):
        await asyncio.Event().wait()

    def ark(_):
        pytest.fail("Disabled Ark must never receive a request")

    settings = replace(SETTINGS, l1_enabled=True, workbuddy_timeout=0.7, l1_timeout=0.1, total_timeout=0.3,
                       l2_key="configured", l2_model="ark")
    app = create_app(settings, l1=Web(), transport=httpx.MockTransport(ark),
                     workbuddy_transport=httpx.MockTransport(delayed))
    with TestClient(app) as client:
        result = client.post(PATH, headers=AUTH, json=DOUBAOS)
        assert result.headers["X-Gateway-Upstream"] == "l1_web"
        assert result.headers["X-Gateway-Fallback-Reason"] == "workbuddy_timeout"
