import json
from time import monotonic

import httpx

from ..config import Settings
from ..errors import CredentialRejected, UnsentTimeout, UpstreamError
from ..media import PreparedImage
from ..schemas import ChatRequest
from .base import UpstreamReply
from .openai_transport import completion_payload, completion_url_base, read_body, read_completion, read_sse

CHANNEL = "workbuddy"


def invalid_response() -> UpstreamError:
    return UpstreamError(502, "workbuddy_invalid_response", "WorkBuddy returned an invalid or incomplete completion")


def error_from(status: int, error: dict, retry_after: str = "") -> UpstreamError:
    code = error.get("code")
    kind = error.get("type")
    delay = int(retry_after) if retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 9 else None
    if (code in ("content_filter", "content_blocked", "content_policy_violation", "content_policy_rejected")
            or kind in ("content_filter", "content_policy_violation", "content_policy_rejected")):
        return UpstreamError(422, "upstream_content_filtered", "Upstream filtered the response")
    if code == "key_quota_exceeded":
        return CredentialRejected(429, "workbuddy_quota_exhausted", "WorkBuddy client quota is exhausted", retry_after=delay)
    if code in ("insufficient_credits", "insufficient_quota", "quota_exhausted"):
        return UpstreamError(429, "workbuddy_quota_exhausted", "WorkBuddy quota is exhausted", retry_after=delay)
    if code in ("model_unavailable", "model_locked"):
        return UpstreamError(503, "workbuddy_model_unavailable", "WorkBuddy model is unavailable", retry_after=delay)
    if code in ("upstream_busy", "queue_full"):
        return UpstreamError(503, "workbuddy_busy", "WorkBuddy capacity full", retry_after=delay or 5)
    if code in ("no_available_account", "no_healthy_account"):
        return UpstreamError(503, "workbuddy_no_available_account", "No eligible account", retry_after=delay)
    if (status in {401, 403} or code in ("key_disabled", "key_expired", "key_deleted", "model_not_allowed",
                                        "invalid_api_key", "target_not_allowed")
            or kind in ("authentication_error", "permission_error")):
        return CredentialRejected(502, "workbuddy_auth_error", "WorkBuddy authentication or model access failed")
    if status == 429 or kind == "rate_limit_error" or code == "rate_limit_exceeded":
        return UpstreamError(429, "workbuddy_rate_limited", "WorkBuddy rate limit reached", retry_after=delay or 30)
    if status in (408, 504) or code == "upstream_timeout":
        return UpstreamError(504, "workbuddy_timeout", "WorkBuddy timed out")
    if status >= 500:
        return UpstreamError(503, "workbuddy_unavailable", "WorkBuddy upstream is unavailable",
                             retry_after=delay)
    if status >= 400:
        return UpstreamError(502, "workbuddy_request_rejected", f"WorkBuddy rejected the request (HTTP {status})")
    return invalid_response()


def parse_document(body: bytes) -> dict:
    document = json.loads(body)
    if not isinstance(document, dict):
        raise invalid_response()
    if "error" in document and document["error"] is not None:
        error = document["error"]
        if not isinstance(error, dict):
            raise invalid_response()
        status = error.get("status", error.get("code"))
        raise error_from(status if type(status) is int else 200, error)
    return document


class WorkBuddyUpstream:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, *, key: str | None = None):
        self.settings = settings
        self.client = client
        self.base = completion_url_base(settings.workbuddy_url)
        self.headers = {"Authorization": f"Bearer {settings.workbuddy_key if key is None else key}"}

    async def _request(self, method: str, url: str, payload: dict | None = None) -> dict | UpstreamReply:
        try:
            async with self.client.stream(
                method, url, headers=self.headers,
                json=payload, timeout=self.settings.workbuddy_timeout,
            ) as response:
                if not response.is_success:
                    try:
                        document = json.loads(await read_body(response, CHANNEL))
                    except (ValueError, RecursionError):
                        document = {}
                    detail = document.get("error") if isinstance(document, dict) else None
                    raise error_from(response.status_code, detail if isinstance(detail, dict) else {},
                                     response.headers.get("Retry-After", ""))
                if response.headers.get("content-type", "").split(";")[0].strip().lower() == "text/event-stream":
                    if payload is None:
                        raise invalid_response()
                    return await read_sse(
                        response, CHANNEL, parse_document, invalid_response,
                        first_content_deadline=monotonic() + self.settings.workbuddy_first_content_timeout,
                    )
                return parse_document(await read_body(response, CHANNEL))
        except httpx.ConnectTimeout:
            raise UnsentTimeout(504, "workbuddy_timeout", "WorkBuddy connection timed out") from None
        except httpx.PoolTimeout:
            raise error_from(503, {"code": "upstream_busy"}) from None
        except httpx.TimeoutException:
            raise error_from(408, {}) from None
        except httpx.RequestError:
            raise UpstreamError(502, "workbuddy_network_error", "WorkBuddy connection failed") from None
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            raise invalid_response() from None

    async def complete(self, request: ChatRequest, images: tuple[PreparedImage, ...]) -> UpstreamReply:
        model = (self.settings.workbuddy_vision_model if images else "") or self.settings.workbuddy_model
        payload = completion_payload(request, images, "cn:" + model.removeprefix("cn:"),
                                     self.settings.workbuddy_native_json, join_user_turn=True)
        result = await self._request("POST", self.base + "/chat/completions", payload)
        return result if isinstance(result, UpstreamReply) else read_completion(result, invalid_response)

    async def probe(self) -> None:
        await self._request("GET", self.base.removesuffix("/v1") + "/healthz")
        catalog = await self._request("GET", self.base + "/models")
        entries = catalog.get("data") if isinstance(catalog, dict) else None
        if not isinstance(entries, list):
            raise invalid_response()
        listed = {
            entry["id"].removeprefix("cn:") for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
        expected = {self.settings.workbuddy_model.removeprefix("cn:")}
        if self.settings.workbuddy_supports_vision and self.settings.workbuddy_vision_model:
            expected.add(self.settings.workbuddy_vision_model.removeprefix("cn:"))
        if not expected <= listed:
            raise UpstreamError(502, "workbuddy_model_unlisted", "Configured WorkBuddy model is absent from the catalog")
        request = ChatRequest.model_validate({
            "model": "doubao-workbuddy-only",
            "messages": [{"role": "user", "content": "Reply with exactly OK, without punctuation."}],
            "max_tokens": 128,
        })
        reply = await self.complete(request, ())
        if reply.finish_reason == "content_filter":
            raise error_from(422, {"code": "content_filter"})
        if reply.finish_reason != "stop" or reply.content.strip().upper() != "OK":
            raise invalid_response()
