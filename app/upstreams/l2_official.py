import json

import httpx

from ..config import Settings
from ..errors import CredentialRejected, RateLimited, UnsentTimeout, UpstreamError
from ..schemas import RESILIENT, ChatRequest
from .base import UpstreamReply

MAX_REPLY_BYTES = 4 * 1024 * 1024


class ArkUpstream:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client

    async def complete(self, request: ChatRequest) -> UpstreamReply:
        if not self.settings.l2_configured:
            raise UpstreamError(503, "l2_unconfigured", "Official upstream is unconfigured")
        payload = request.model_dump(mode="json", exclude_none=True)
        payload["model"] = self.settings.l2_model
        if request.model == RESILIENT:
            payload["service_tier"] = "default"
        if request.expects_json or request.model == RESILIENT:
            payload["thinking"] = {"type": "disabled"}
        return await _complete(self.client, self.settings.l2_url, self.settings.l2_key, payload,
                               dedicated=request.model == RESILIENT, channel="l2")


class ShengsuanyunUpstream:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client

    async def complete(self, request: ChatRequest) -> UpstreamReply:
        if request.model != RESILIENT or not self.settings.ssy_enabled or not self.settings.ssy_key:
            raise UpstreamError(503, "shengsuanyun_disabled", "Shengsuanyun is disabled")
        payload = request.model_dump(mode="json", exclude_none=True)
        payload.update(model=self.settings.ssy_model, stream=False, thinking={"type": "disabled"})
        return await _complete(self.client, self.settings.ssy_url, self.settings.ssy_key, payload,
                               dedicated=True, channel="shengsuanyun")


async def _complete(client, url, key, payload, *, dedicated, channel):
    headers = {"Authorization": f"Bearer {key}"}
    timeout = httpx.Timeout(client.timeout)
    if dedicated:
        timeout.connect = min(5, timeout.connect or 5)
    received_headers = False
    try:
        async with client.stream("POST", url, json=payload, headers=headers, timeout=timeout) as response:
            received_headers = True
            if dedicated and response.status_code == 401:
                raise CredentialRejected(401, f"{channel}_auth_error", "Provider rejected API key")
            if dedicated and response.status_code == 403:
                # A generic forbidden response can also be a policy rejection.
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 16384:
                        break
                if len(data) <= 16384:
                    try:
                        code = json.loads(data)["error"]["code"]
                    except (ValueError, TypeError, KeyError, RecursionError):
                        code = None
                    if code in ("InvalidApiKey", "InvalidApiKey.Expired", "InvalidApiKey.NotFound",
                                "invalid_api_key", "api_key_expired"):
                        raise CredentialRejected(403, f"{channel}_auth_error", "Provider rejected API key")
            if response.status_code == 429:
                raise RateLimited()
            if not response.is_success:
                raise UpstreamError(502, f"{channel}_http_error", f"Paid upstream returned HTTP {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                body.extend(chunk)
                if len(body) > MAX_REPLY_BYTES:
                    raise UpstreamError(502, f"{channel}_response_too_large", "Paid upstream reply exceeded the size limit")
    except httpx.ConnectTimeout:
        if dedicated and not received_headers:
            raise UnsentTimeout(504, f"{channel}_connect_timeout", "Provider connection timed out") from None
        raise UpstreamError(504, f"{channel}_timeout", "Paid upstream timed out") from None
    except httpx.TimeoutException:
        raise UpstreamError(504, f"{channel}_timeout", "Paid upstream timed out") from None
    except httpx.RequestError:
        raise UpstreamError(502, f"{channel}_network_error", "Paid upstream connection failed") from None
    try:
        document = json.loads(body)
        choice = document["choices"][0]
        content = choice["message"]["content"]
        finish = choice.get("finish_reason")
        if dedicated and finish not in ("stop", "content_filter", "length"):
            raise ValueError()
        finish = finish or "stop"
        if not isinstance(content, str) or not isinstance(finish, str):
            raise TypeError()
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        raise UpstreamError(502, f"{channel}_invalid_response", "Paid upstream returned an invalid completion") from None
    usage = document.get("usage")
    usage_keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    safe_usage = {
        key: usage[key]
        for key in usage_keys
        if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0
    }
    return UpstreamReply(content, finish, safe_usage or None)
