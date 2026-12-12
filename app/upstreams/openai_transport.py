import asyncio
import base64
from collections.abc import Callable
from time import monotonic

import httpx

from ..errors import UpstreamError
from ..media import PreparedImage
from ..schemas import ChatRequest
from .base import UpstreamReply
from .l2_official import MAX_REPLY_BYTES

JSON_INSTRUCTION = "Return exactly one valid JSON object, with no Markdown or surrounding text."


def completion_url_base(url: str) -> str:
    base = url.rstrip("/").removesuffix("/chat/completions")
    return base if base.endswith("/v1") else base + "/v1"


def completion_payload(
    request: ChatRequest, images: tuple[PreparedImage, ...], model: str, native_json: bool,
    *, join_user_turn: bool = False,
) -> dict:
    payload = request.model_dump(mode="json", exclude_none=True)
    payload.update(model=model, stream=True)
    messages = payload["messages"]
    for image in images:
        part = messages[image.message_index]["content"][image.part_index]
        part["image_url"]["url"] = "data:image/jpeg;base64," + base64.b64encode(image.jpeg).decode("ascii")
    if not (request.expects_json and native_json):
        payload.pop("response_format", None)
        if request.expects_json:
            last_user = messages[-1] if join_user_turn and messages[-1]["role"] == "user" else None
            if last_user is None:
                messages.append({"role": "user", "content": JSON_INSTRUCTION})
            elif isinstance(last_user["content"], list):
                last_user["content"].append({"type": "text", "text": JSON_INSTRUCTION})
            else:
                last_user["content"] += "\n\n" + JSON_INSTRUCTION
    return payload


def usage_from(document: dict) -> dict[str, int]:
    usage = document.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {
        key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(usage.get(key)) is int and usage[key] >= 0
    }


async def bounded_bytes(response: httpx.Response, channel: str):
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_REPLY_BYTES:
            raise UpstreamError(502, f"{channel}_response_too_large", "Upstream reply exceeded the size limit")
        yield chunk


async def read_body(response: httpx.Response, channel: str) -> bytes:
    return b"".join([chunk async for chunk in bounded_bytes(response, channel)])


async def sse_events(response: httpx.Response, channel: str):
    buffer = bytearray()
    data = []
    start = 0
    async for chunk in bounded_bytes(response, channel):
        buffer.extend(chunk)
        consumed = 0
        while (end := buffer.find(b"\n", start)) != -1:
            line = bytes(buffer[consumed:end]).removesuffix(b"\r")
            consumed = start = end + 1
            if not line and data:
                yield b"\n".join(data)
                data.clear()
            elif line == b"data" or line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
        start = len(buffer) - consumed
        if consumed:
            del buffer[:consumed]


async def read_sse(
    response: httpx.Response,
    channel: str,
    parse_document: Callable[[bytes], dict],
    invalid_response: Callable[[], UpstreamError],
    *,
    first_content_deadline: float | None = None,
) -> UpstreamReply:
    parts = []
    usage = {}
    finish = None
    events = sse_events(response, channel)
    try:
        while True:
            try:
                if first_content_deadline is None:
                    event = await anext(events)
                else:
                    event = await asyncio.wait_for(anext(events), first_content_deadline - monotonic())
            except StopAsyncIteration:
                raise invalid_response() from None
            except TimeoutError:
                raise UpstreamError(504, f"{channel}_first_content_timeout",
                                    "Upstream did not start returning completion text in time") from None
            if event == b"[DONE]":
                break
            document = parse_document(event)
            usage.update(usage_from(document))
            choices = document.get("choices", [])
            if not choices:
                continue
            choice = choices[0]
            delta = choice.get("delta", {})
            content = delta.get("content")
            if content is not None:
                if not isinstance(content, str):
                    raise invalid_response()
                parts.append(content)
                if content.strip():
                    first_content_deadline = None
            reason = choice.get("finish_reason")
            if reason is not None:
                if not isinstance(reason, str) or not reason:
                    raise invalid_response()
                finish = reason
                if finish in {"content_filter", "length"}:
                    first_content_deadline = None
    finally:
        await events.aclose()
    if finish is None or (not parts and finish not in {"content_filter", "length"}):
        raise invalid_response()
    return UpstreamReply("".join(parts), finish, usage or None)


def read_completion(document: dict, invalid_response: Callable[[], UpstreamError]) -> UpstreamReply:
    try:
        choice = document["choices"][0]
        finish = choice.get("finish_reason") or "stop"
        content = choice["message"].get("content")
        if content is None and finish in {"content_filter", "length"}:
            content = ""
        if not isinstance(content, str) or not isinstance(finish, str):
            raise invalid_response()
    except (TypeError, AttributeError, KeyError, IndexError):
        raise invalid_response() from None
    return UpstreamReply(content, finish, usage_from(document) or None)
