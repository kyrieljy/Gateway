import json

import httpx

from ..config import Settings
from ..errors import RateLimited, UpstreamError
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
        headers = {"Authorization": f"Bearer {self.settings.l2_key}"}
        try:
            async with self.client.stream("POST", self.settings.l2_url, json=payload, headers=headers) as response:
                if response.status_code == 429:
                    raise RateLimited()
                if not response.is_success:
                    raise UpstreamError(502, "l2_http_error", f"Official upstream returned HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > MAX_REPLY_BYTES:
                        raise UpstreamError(502, "l2_response_too_large", "Official upstream reply exceeded the size limit")
        except httpx.TimeoutException:
            raise UpstreamError(504, "l2_timeout", "Official upstream timed out") from None
        except httpx.RequestError:
            raise UpstreamError(502, "l2_network_error", "Official upstream connection failed") from None
        try:
            document = json.loads(body)
            choice = document["choices"][0]
            content = choice["message"]["content"]
            finish = choice.get("finish_reason")
            if request.model == RESILIENT and finish not in ("stop", "content_filter", "length"):
                raise ValueError()
            finish = finish or "stop"
            if not isinstance(content, str) or not isinstance(finish, str):
                raise TypeError()
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
            raise UpstreamError(502, "l2_invalid_response", "Official upstream returned an invalid completion") from None
        usage = document.get("usage")
        usage_keys = ("prompt_tokens", "completion_tokens", "total_tokens")
        safe_usage = {
            key: usage[key]
            for key in usage_keys
            if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0
        }
        return UpstreamReply(content, finish, safe_usage or None)
