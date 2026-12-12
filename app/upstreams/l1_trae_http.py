import json

import httpx

from ..config import Settings
from ..errors import UpstreamError
from ..media import PreparedImage
from ..schemas import ChatRequest
from .base import UpstreamReply
from .openai_transport import completion_payload, completion_url_base, read_body, read_completion, read_sse


def invalid_response() -> UpstreamError:
    return UpstreamError(502, "trae_invalid_response", "Trae returned an invalid or incomplete completion")


def check_error(status: int) -> None:
    if status in {401, 403}:
        raise UpstreamError(502, "trae_auth_error", "Trae authentication or access failed")
    if status == 429:
        raise UpstreamError(429, "trae_rate_limited", "Trae rate limit reached")
    if status == 408:
        raise UpstreamError(504, "trae_timeout", "Trae timed out")
    if status >= 500:
        raise UpstreamError(502, "trae_unavailable", "Trae upstream is unavailable")
    if not 200 <= status < 300:
        raise UpstreamError(502, "trae_request_rejected", f"Trae rejected the request (HTTP {status})")


def parse_document(body: bytes) -> dict:
    document = json.loads(body)
    if not isinstance(document, dict):
        raise invalid_response()
    error = document.get("error")
    if error is not None:
        if isinstance(error, dict):
            code = error.get("code")
            message = error.get("message")
            if code in ("content_filter", "content_policy_violation"):
                raise UpstreamError(422, "upstream_content_filtered", "Upstream filtered the response")
            if code in (4011, "4011", "rate_limit_exceeded", "insufficient_quota", "quota_exhausted") or (
                isinstance(message, str)
                and message.removeprefix("Trae SOLO upstream failed: ").startswith("solo error 4011:")
            ):
                check_error(429)
            if code in ("invalid_api_key", "authentication_error"):
                check_error(401)
            status = error.get("status", code)
            if type(status) is int:
                check_error(status)
        raise invalid_response()
    return document


class TraeUpstream:
    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.settings = settings
        self.client = client
        self.base = completion_url_base(settings.trae_url)
        self.headers = {"Authorization": f"Bearer {settings.trae_key}"}

    async def _request(self, method: str, path: str, payload: dict | None = None) -> dict | UpstreamReply:
        try:
            async with self.client.stream(
                method, self.base + path, params={"realm": "cn"}, headers=self.headers,
                json=payload, timeout=self.settings.trae_timeout,
            ) as response:
                if response.status_code in {400, 422, 502}:
                    try:
                        body = await read_body(response, "trae")
                        parse_document(body)
                    except UpstreamError as error:
                        if error.code in {"upstream_content_filtered", "trae_rate_limited"}:
                            raise
                    except (ValueError, RecursionError):
                        pass
                check_error(response.status_code)
                if response.headers.get("content-type", "").split(";")[0].strip().lower() == "text/event-stream":
                    if payload is None:
                        raise invalid_response()
                    return await read_sse(response, "trae", parse_document, invalid_response)
                return parse_document(await read_body(response, "trae"))
        except httpx.TimeoutException:
            check_error(408)
        except httpx.RequestError:
            raise UpstreamError(502, "trae_network_error", "Trae connection failed") from None
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            raise invalid_response() from None

    async def complete(self, request: ChatRequest, images: tuple[PreparedImage, ...]) -> UpstreamReply:
        payload = completion_payload(request, images, self.settings.trae_model, self.settings.trae_native_json)
        result = await self._request("POST", "/chat/completions", payload)
        return result if isinstance(result, UpstreamReply) else read_completion(result, invalid_response)

    async def probe(self) -> None:
        catalog = await self._request("GET", "/models")
        entries = catalog.get("data") if isinstance(catalog, dict) else None
        if not isinstance(entries, list) or not any(
            isinstance(entry, dict) and entry.get("id") == self.settings.trae_model for entry in entries
        ):
            raise UpstreamError(502, "trae_model_unlisted", "Trae model is absent from the CN catalog")
        request = ChatRequest.model_validate({
            "model": "doubao-trae-only", "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 128,
        })
        reply = await self.complete(request, ())
        if reply.finish_reason != "stop" or reply.content.strip().upper() != "OK":
            raise invalid_response()
