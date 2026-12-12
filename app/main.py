import asyncio
import hashlib
import logging
import secrets
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from .config import Settings
from .errors import GatewayError
from .media import MAX_BODY_BYTES, prepare_images
from .monitor_store import Recorder, Store, now
from .replay import ReplayWindow
from .router import GatewayRouter, before_deadline
from .schemas import MODELS, ChatRequest
from .upstreams.base import WebUpstream
from .upstreams.l1_trae_http import TraeUpstream
from .upstreams.l1_workbuddy_http import WorkBuddyUpstream
from .upstreams.l2_official import ArkUpstream

logger = logging.getLogger("uvicorn.error")

def require_token(request: Request, tokens: tuple[str, ...]) -> bytes:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    provided = token.encode("utf-8")
    if scheme.lower() != "bearer" or not any(
        secrets.compare_digest(provided, expected.encode("utf-8")) for expected in tokens
    ):
        raise GatewayError(401, "unauthorized", "A valid Bearer token is required")
    return provided


async def read_chat(request: Request, client_token: bytes) -> tuple[ChatRequest, bytes]:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise GatewayError(413, "request_too_large", "Request exceeds the body size limit")
        body.extend(chunk)
    try:
        chat = ChatRequest.model_validate_json(body)
    except (ValidationError, RecursionError):
        raise GatewayError(400, "invalid_request", "Invalid chat completion request") from None
    if chat.stream:
        raise GatewayError(400, "stream_unsupported", "This endpoint supports non-streaming requests")
    digest = hashlib.sha256(client_token + b"\x00")
    digest.update(body)
    return chat, digest.digest()


def create_app(
    settings: Settings | None = None,
    *,
    l1: WebUpstream | dict[str, WebUpstream] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    trae_transport: httpx.AsyncBaseTransport | None = None,
    workbuddy_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    browsers = {}
    if settings.l1_enabled and l1 is None:
        if not settings.l1_web_authorized:
            raise ValueError("Set L1_WEB_AUTHORIZED=true after confirming the planned use is permitted")
        from .upstreams.l1_doubao_web import DoubaoWeb
        from .upstreams.selectors import Selectors

        selectors = Selectors.load(settings.l1_selectors_file)
        browsers = {
            profile.id: DoubaoWeb(
                profile.directory, selectors, headless=settings.l1_headless, channel=settings.l1_browser_channel,
            )
            for profile in settings.profiles
        }
        l1 = browsers

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(
            transport=transport,
            timeout=settings.l2_timeout,
            follow_redirects=False,
        ) as client, httpx.AsyncClient(
            transport=trae_transport,
            timeout=settings.trae_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as trae_client, httpx.AsyncClient(
            transport=workbuddy_transport,
            timeout=settings.workbuddy_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as workbuddy_client:
            trae = TraeUpstream(settings, trae_client) if settings.trae_enabled else None
            workbuddy = WorkBuddyUpstream(settings, workbuddy_client) if settings.workbuddy_enabled else None
            app.state.router = GatewayRouter(settings, ArkUpstream(settings, client), l1, trae, workbuddy)
            recorder = Recorder(settings.monitor_db) if settings.monitor_db else None
            app.state.router.recorder = recorder
            writer = asyncio.create_task(recorder.run()) if recorder else None
            app.state.replays = ReplayWindow()
            try:
                yield
            finally:
                await app.state.replays.close()
                if recorder and writer:
                    await recorder.queue.put(None)
                    await writer
                await asyncio.gather(*(browser.close() for browser in browsers.values()))

    app = FastAPI(title="ModelGateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def request_metadata(request: Request, call_next):
        request.state.started = time.monotonic()
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Gateway-Latency-Ms"] = str(int((time.monotonic() - request.state.started) * 1000))
        return response

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, error: GatewayError):
        if error.status >= 500:
            logger.warning("Gateway request %s failed: HTTP %s %s (%s)", request.state.request_id, error.status, error.code, error)
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else {}
        if error.retry_after is not None:
            headers["Retry-After"] = str(error.retry_after)
        return JSONResponse(
            {"error": {"type": "gateway_error", "code": error.code, "message": str(error)}},
            status_code=error.status,
            headers=headers,
        )

    @app.get("/health")
    async def health(request: Request):
        status = request.app.state.router.status()
        return {"status": "ok", "l1_state": status["l1_state"], "l2_configured": status["l2_configured"]}

    @app.get("/status")
    async def status(request: Request):
        require_token(request, (settings.admin_token,))
        return request.app.state.router.status()

    @app.post("/admin/circuit/reset")
    async def reset(request: Request, profile_id: str | None = None, site: bool = False):
        require_token(request, (settings.admin_token,))
        await request.app.state.router.reset(profile_id, site=site)
        return request.app.state.router.status()

    @app.post("/admin/circuit/pause")
    async def pause(request: Request, profile_id: str | None = None):
        require_token(request, (settings.admin_token,))
        await request.app.state.router.pause(profile_id)
        return request.app.state.router.status()

    @app.post("/admin/trae/probe")
    async def probe_trae(request: Request):
        require_token(request, (settings.admin_token,))
        router = request.app.state.router
        await router.probe_http(router.trae)
        return router.status()

    @app.post("/admin/workbuddy/probe")
    async def probe_workbuddy(request: Request):
        require_token(request, (settings.admin_token,))
        router = request.app.state.router
        await router.probe_http(router.workbuddy)
        return router.status()

    def monitor_store(request):
        require_token(request, (settings.admin_token,))
        if not settings.monitor_db:
            raise GatewayError(503, "monitor_disabled", "Monitoring disabled")
        return Store(settings.monitor_db)

    @app.get("/admin/monitor/status")
    def monitor_status(request: Request):
        store = monitor_store(request)
        return {"latest": store.get("latest"), "health": store.get("health"), "delivery": store.get("delivery"),
                "heartbeat": store.get("heartbeat"), "today": store.stats(now().date().isoformat())}

    @app.post("/admin/monitor/{action}", status_code=202)
    def monitor_action(request: Request, action: str):
        store = monitor_store(request)
        if action not in {"check", "checkin", "test-notify"}:
            raise GatewayError(404, "unknown_action", "Unknown monitor action")
        store.enqueue(action)
        return {"queued": action}

    @app.get("/v1/models")
    async def models(request: Request):
        require_token(request, settings.api_keys)
        return {
            "object": "list",
            "data": [{"id": model, "object": "model", "created": 0, "owned_by": "doubao-gateway"} for model in MODELS],
        }

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        token = require_token(request, settings.api_keys)
        deadline = request.state.started + settings.total_timeout
        try:
            chat, key = await before_deadline(read_chat(request, token), deadline - time.monotonic(), "request_timeout")
        except ClientDisconnect:
            raise GatewayError(400, "client_disconnected", "Request body was interrupted") from None
        async def complete():
            router = request.app.state.router
            try:
                images = await before_deadline(
                    asyncio.to_thread(prepare_images, chat), deadline - time.monotonic(), "request_timeout"
                )
                result = await router.complete(chat, images, deadline)
            except (Exception, asyncio.CancelledError):
                if router.recorder:
                    router.recorder.emit("gateway", "failed")
                raise
            if router.recorder:
                route = ""
                if result.upstream == "l2_official":
                    if result.reason.startswith("workbuddy_"):
                        route = "fallback"
                    elif images and result.reason == "none":
                        route = "images"
                router.recorder.emit("gateway", "ok", route)
            return result

        reused = False
        if chat.model == "doubao-gateway" or (
            chat.model == "doubao-web-only" and settings.l1_enabled
        ) or chat.model in {"doubao-trae-only", "doubao-workbuddy-only"}:
            result, reused = await request.app.state.replays.run(key, complete)
        else:
            result = await complete()
        data = {
            "id": f"chatcmpl-{request.state.request_id}",
            "created": int(time.time()),
            "object": "chat.completion",
            "model": chat.model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": result.reply.content},
                "finish_reason": result.reply.finish_reason,
            }],
        }
        if result.reply.usage is not None:
            data["usage"] = result.reply.usage
        headers = {
            "X-Gateway-Upstream": result.upstream,
            "X-Gateway-Fallback-Reason": result.reason,
            "X-Gateway-Reused": "true" if reused else "false",
        }
        if result.profile_id:
            headers["X-Gateway-Profile"] = result.profile_id
        if result.reply.repair_kind:
            headers["X-Gateway-JSON-Repair"] = result.reply.repair_kind
        return JSONResponse(data, headers=headers)

    return app
