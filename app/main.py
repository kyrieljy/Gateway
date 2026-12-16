import asyncio
import hashlib
import logging
import re
import secrets
import time
from collections import Counter
from contextvars import ContextVar
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from .config import Settings
from .errors import GatewayError
from .failover import Failover, L3_REASONS, REASONS, authorized
from .media import MAX_BODY_BYTES
from .monitor_store import Recorder, Store, now, read_quota
from .replay import ReplayWindow
from .router import GatewayRouter, before_deadline
from .schemas import MODELS, RESILIENT, ChatRequest
from .upstreams.base import WebUpstream
from .upstreams.l1_trae_http import TraeUpstream
from .upstreams.l1_workbuddy_http import WorkBuddyUpstream
from .upstreams.l2_official import ArkUpstream, ShengsuanyunUpstream

logger = logging.getLogger("uvicorn.error")
request_id = ContextVar("gateway_request_id", default="")


async def forward_id(request: httpx.Request):
    if request_id.get():
        request.headers["X-Request-ID"] = request_id.get()


def require_token(request: Request, tokens: tuple[str, ...]) -> bytes:
    if len(request.headers.getlist("authorization")) != 1:
        raise GatewayError(401, "unauthorized", "One Bearer token is required")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    provided = token.encode("utf-8")
    if scheme.lower() != "bearer" or not any(
        secrets.compare_digest(provided, expected.encode("utf-8")) for expected in tokens
    ):
        raise GatewayError(401, "unauthorized", "A valid Bearer token is required")
    return provided


def client_identity(request, settings):
    token = require_token(request, settings.api_keys + settings.listingo_api_keys)
    return token, any(secrets.compare_digest(token, key.encode()) for key in settings.listingo_api_keys)


def identifier(request, name):
    values = request.headers.getlist(name)
    return values[0] if len(values) == 1 and re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", values[0]) else ""


async def read_chat(request: Request, client_token: bytes, tenant: str = "", *,
                    dedicated=False) -> tuple[ChatRequest, bytes]:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise GatewayError(413, "request_too_large", "Request exceeds the body size limit")
        body.extend(chunk)
    try:
        chat = ChatRequest.model_validate_json(body)
    except ValidationError as error:
        if dedicated and any(item["loc"] == ("model",) and item["type"] == "literal_error"
                             for item in error.errors(include_input=False, include_url=False)):
            raise GatewayError(403, "model_not_allowed", "Model not allowed") from None
        raise GatewayError(400, "invalid_request", "Invalid chat completion request") from None
    except RecursionError:
        raise GatewayError(400, "invalid_request", "Invalid chat completion request") from None
    if chat.stream:
        raise GatewayError(400, "stream_unsupported", "This endpoint supports non-streaming requests")
    digest = hashlib.sha256(hashlib.sha256(client_token).digest() + tenant.encode() + b"\x00")
    digest.update(body)
    return chat, digest.digest()


def create_app(
    settings: Settings | None = None,
    *,
    l1: WebUpstream | dict[str, WebUpstream] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    trae_transport: httpx.AsyncBaseTransport | None = None,
    workbuddy_transport: httpx.AsyncBaseTransport | None = None,
    ssy_transport: httpx.AsyncBaseTransport | None = None,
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
            event_hooks={"request": [forward_id]},
            transport=transport,
            timeout=settings.l2_timeout,
            follow_redirects=False,
        ) as client, httpx.AsyncClient(
            event_hooks={"request": [forward_id]},
            transport=ssy_transport,
            timeout=settings.ssy_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as ssy_client, httpx.AsyncClient(
            event_hooks={"request": [forward_id]},
            transport=trae_transport,
            timeout=settings.trae_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as trae_client, httpx.AsyncClient(
            event_hooks={"request": [forward_id]},
            transport=workbuddy_transport,
            timeout=settings.workbuddy_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as workbuddy_client:
            trae = TraeUpstream(settings, trae_client) if settings.trae_enabled else None
            workbuddy = WorkBuddyUpstream(settings, workbuddy_client) if settings.workbuddy_enabled else None
            dedicated = WorkBuddyUpstream(settings, workbuddy_client, key=settings.listingo_workbuddy_key) \
                if settings.listingo_workbuddy_key else None
            app.state.router = GatewayRouter(settings, ArkUpstream(settings, client), l1, trae, workbuddy, dedicated)
            app.state.failover = Failover(app.state.router, ShengsuanyunUpstream(settings, ssy_client))
            if settings.ark_enabled:
                await asyncio.to_thread(app.state.failover.budget.initialize)
            if settings.ssy_enabled:
                await asyncio.to_thread(app.state.failover.ssy_budget.initialize)
            recorder = Recorder(settings.monitor_db) if settings.monitor_db else None
            app.state.router.recorder = recorder
            writer = asyncio.create_task(recorder.run()) if recorder else None
            app.state.replays = ReplayWindow()
            try:
                yield
            finally:
                await app.state.replays.close()
                app.state.router.images.close()
                if recorder and writer:
                    await recorder.queue.put(None)
                    await writer
                await asyncio.gather(*(browser.close() for browser in browsers.values()))

    app = FastAPI(title="ModelGateway", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    # Bounded dimensions only, no request data, secrets, IPs or tenant identifiers.
    security_counts = Counter()

    @app.middleware("http")
    async def request_metadata(request: Request, call_next):
        request.state.started = time.monotonic()
        request.state.request_id = identifier(request, "X-Request-ID") or uuid4().hex
        context = request_id.set(request.state.request_id)
        try:
            response = await call_next(request)
        finally:
            request_id.reset(context)
        if request.url.path.startswith(("/v1/", "/admin/", "/status")):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            if response.status_code in (401, 403, 429):
                security_counts[str(response.status_code)] += 1
            if request.url.path == "/v1/chat/completions" and request.method == "POST":
                group = getattr(request.state, "security_group", "unauthenticated")
                security_counts[group] += 1
                if response.headers.get("X-Gateway-Reused") == "true":
                    security_counts["reused"] += 1
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Gateway-Latency-Ms"] = str(int((time.monotonic() - request.state.started) * 1000))
        return response

    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, error: GatewayError):
        if error.status >= 500:
            logger.warning("Gateway request %s failed: HTTP %s %s", request.state.request_id, error.status, error.code)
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

    @app.get("/admin/security/overview")
    def security_overview(request: Request):
        require_token(request, (settings.admin_token,))
        failover = request.app.state.failover
        return {"mode": "observe", "since_start": dict(security_counts),
                "reconciliation": {"ark": failover.budget.reconciliation_status(),
                                   "shengsuanyun": failover.ssy_budget.reconciliation_status()},
                "listingo_budgets": {"ark": failover.budget.status(),
                                     "shengsuanyun": failover.ssy_budget.status()}}

    @app.get("/admin/capacity")
    async def capacity(request: Request):
        require_token(request, (settings.admin_token,))
        result = request.app.state.router.capacity()
        await request.app.state.failover.capacity(result["channels"])
        quota = None
        if settings.monitor_db:
            quota = await asyncio.to_thread(read_quota, settings.monitor_db, settings.listingo_workbuddy_key)
        result["channels"]["listingo"]["quota"] = {
            "known": False, "updated_at": None, "daily": None, "total": None, "balance": None, **(quota or {})}
        if quota and quota.get("blocked"):
            result["channels"]["listingo"].update(available=0, text_available=0, vision_available=0)
        return result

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
        token, dedicated = client_identity(request, settings)
        allowed = ("doubao-workbuddy-only",) if dedicated else MODELS
        if dedicated and authorized(settings, token):
            allowed += (RESILIENT,)
        return {
            "object": "list",
            "data": [{"id": model, "object": "model", "created": 0, "owned_by": "doubao-gateway"} for model in allowed],
        }

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        token, dedicated = client_identity(request, settings)
        request.state.security_group = "dedicated" if dedicated else "general"
        router = request.app.state.router
        tenant = identifier(request, "X-Tenant-ID")
        deadline = request.state.started + min(settings.total_timeout, 210)
        router.metrics.count("gateway", "requests")
        if dedicated:
            router.metrics.count("listingo", "requests")
        try:
            chat, key = await before_deadline(read_chat(request, token, tenant, dedicated=dedicated),
                                              deadline - time.monotonic(), "request_timeout")
        except ClientDisconnect:
            raise GatewayError(400, "client_disconnected", "Request body was interrupted") from None
        resilient = chat.model == RESILIENT
        task_types = request.headers.getlist("X-Listingo-Task-Type")
        if dedicated and task_types and (len(task_types) != 1 or task_types[0] not in {"ordinary", "hosted", "auxiliary"}):
            raise GatewayError(400, "invalid_request", "Invalid task type")
        if resilient and (not dedicated or not authorized(settings, token) or task_types != ["ordinary"]
                          or not re.fullmatch("[0-9a-fA-F]{64}", tenant)):
            router.metrics.count("listingo", "forbidden")
            raise GatewayError(403, "model_not_allowed", "Resilient model requires an authorized ordinary task")
        if dedicated:
            policy = "v2" if resilient else "v1"
            key = hashlib.sha256(f"{policy}/{chat.model}/{task_types[0] if task_types else '-'}/".encode() + key).digest()
        if dedicated and not resilient and chat.model != "doubao-workbuddy-only":
            router.metrics.count("listingo", "forbidden")
            if chat.model in {"doubao-official-only", "doubao-gateway"}:
                router.notify_listingo("paid_route_blocked")
            raise GatewayError(403, "model_not_allowed", "Model not allowed")

        async def complete():
            images = ()
            try:
                with router.metrics.attempt("gateway"):
                    if dedicated:
                        failover = request.app.state.failover
                        with failover.slot(resilient):
                            if resilient:
                                result = await failover.complete(chat, deadline, token, key, request.state.request_id)
                            else:
                                result = await router.complete_listingo(chat, deadline)
                        if not ((result.upstream == "l1_workbuddy" and result.reason == "none") or
                                (resilient and result.upstream == "l2_official" and result.reason in REASONS) or
                                (resilient and settings.ssy_enabled and result.upstream == "l3_shengsuanyun"
                                 and result.reason in L3_REASONS)):
                            if result.upstream in {"l2_official", "l3_shengsuanyun"}:
                                router.metrics.count("listingo", "paid_fallbacks")
                            router.notify_listingo("unexpected_route")
                            raise GatewayError(503, "route_blocked", "Unexpected upstream")
                    else:
                        images = await router.prepare(chat, deadline)
                        result = await router.complete(chat, images, deadline)
            except (Exception, asyncio.CancelledError):
                if router.recorder:
                    router.recorder.emit("gateway", "failed")
                raise
            if router.recorder:
                route = ""
                if result.upstream == "l3_shengsuanyun":
                    route = "shengsuanyun"
                elif result.upstream == "l2_official":
                    if result.reason.startswith("workbuddy_"):
                        route = "fallback"
                    elif images and result.reason == "none":
                        route = "images"
                router.recorder.emit("gateway", "ok", route)
            return result

        reused = False

        def on_reuse(kind):
            router.metrics.count("gateway", kind)
            if dedicated:
                router.metrics.count("listingo", kind)

        if (dedicated and not tenant) or ("X-Tenant-ID" in request.headers and not tenant):
            result = await complete()
        elif resilient or chat.model == "doubao-gateway" or (
            chat.model == "doubao-web-only" and settings.l1_enabled
        ) or chat.model in {"doubao-trae-only", "doubao-workbuddy-only"}:
            result, reused = await before_deadline(
                request.app.state.replays.run(key, complete, cache_errors=not dedicated, on_reuse=on_reuse),
                deadline - time.monotonic(), "request_timeout")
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
        headers["X-Gateway-JSON-Repair"] = result.reply.repair_kind or "none"
        return JSONResponse(data, headers=headers)

    return app
