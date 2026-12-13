import asyncio
import json
import logging
import math
import time
from collections import Counter, deque
from dataclasses import dataclass
from time import monotonic
from typing import Awaitable, TypeVar

from .capacity import Capacity, ImagePool
from .circuit_breaker import CircuitBreaker
from .config import Settings
from .errors import CredentialRejected, GatewayError, InvalidJSON, NeedsLogin, RateLimited, SiteLimited, UpstreamError
from .media import PreparedImage, prepare_images
from .sanitizer import clean_with_repair
from .schemas import ChatRequest, RESILIENT
from .upstreams.base import OfficialUpstream, ProfiledUpstream, UpstreamReply, WebUpstream

T = TypeVar("T")
logger = logging.getLogger("uvicorn.error")


async def before_deadline(operation: Awaitable[T], seconds: float, code: str) -> T:
    try:
        return await asyncio.wait_for(operation, timeout=max(0, seconds))
    except asyncio.TimeoutError:
        raise GatewayError(504, code, "Gateway deadline exceeded") from None


@dataclass(frozen=True)
class Result:
    reply: UpstreamReply
    upstream: str
    reason: str = "none"
    profile_id: str | None = None


def validate_reply(reply: UpstreamReply, request: ChatRequest) -> UpstreamReply:
    if reply.finish_reason == "content_filter":
        raise UpstreamError(422, "upstream_content_filtered", "Upstream filtered the response")
    if request.expects_json and reply.finish_reason == "length":
        raise InvalidJSON()
    content, repair = clean_with_repair(reply.content, request.expects_json)
    return UpstreamReply(content, reply.finish_reason, reply.usage, reply.repair_kind or repair)


@dataclass
class ProfileSlots:
    id: str
    limit: int
    web: WebUpstream
    circuit: CircuitBreaker
    running: int = 0
    epoch: int = 0
    paused: bool = False
    rate_limited: bool = False
    maintenance: bool = False
    last_error: str | None = None

    @property
    def state(self) -> str:
        if self.paused:
            return "paused"
        if self.rate_limited:
            return "rate_limited"
        return self.circuit.state

    @property
    def available(self) -> int:
        if self.maintenance:
            return 0
        if self.state == "closed":
            return self.limit - self.running
        if self.state == "half_open" and not self.running:
            return 1
        return 0

    def success(self) -> None:
        self.circuit.success()
        self.last_error = None

    def fail(self, error: GatewayError) -> None:
        self.last_error = error.code
        if isinstance(error, NeedsLogin):
            self.epoch += 1
            self.circuit.require_login()
        elif isinstance(error, RateLimited):
            self.epoch += 1
            self.rate_limited = True
            self.circuit.failure(force_open=True)
        elif error.code not in {"invalid_json", "upstream_content_filtered"} and not self.circuit.login_required:
            earlier = self.circuit.state
            self.circuit.failure()
            if earlier != self.circuit.state:
                self.epoch += 1


@dataclass
class HttpSlots:
    name: str
    upstream: ProfiledUpstream | None
    limit: int
    timeout: float
    supports_vision: bool
    circuit: CircuitBreaker
    running: int = 0
    epoch: int = 0
    probing: bool = False
    last_error: str | None = None

    @property
    def available(self) -> int:
        if self.upstream is None or self.probing:
            return 0
        if self.circuit.state == "closed":
            return self.limit - self.running
        return int(self.circuit.state == "half_open" and self.running == 0)


def log_invalid_json(text: str, upstream: str) -> None:
    start = text.find("{")
    syntax = "no_object"
    if start >= 0:
        try:
            _, end = json.JSONDecoder().raw_decode(text, start)
            syntax = f"object_ends_at_{end}"
        except json.JSONDecodeError as error:
            syntax = f"{error.msg} at {error.pos}"
        except RecursionError:
            syntax = "too_deep"
    logger.warning("%s reply rejected: chars=%s syntax=%s", upstream, len(text), syntax)


class GatewayRouter:
    def __init__(self, settings: Settings, l2: OfficialUpstream, l1: WebUpstream | dict[str, WebUpstream] | None,
                 trae: ProfiledUpstream | None = None, workbuddy: ProfiledUpstream | None = None,
                 listingo: ProfiledUpstream | None = None):
        self.settings = settings
        self.l2 = l2
        if l1 is not None and not isinstance(l1, dict):
            l1 = {settings.profiles[0].id: l1}
        configs = settings.profiles if settings.l1_enabled and l1 else ()
        self.profiles = {
            config.id: ProfileSlots(config.id, config.slots, l1[config.id], CircuitBreaker(settings.cooldown))
            for config in configs
        }
        self.order = deque(self.profiles.values())
        self.site_limited = False
        self.site_epoch = 0
        self.outcomes: Counter[str] = Counter()
        self.fallbacks: Counter[str] = Counter()
        self.last_l1_error: str | None = None
        self.trae = HttpSlots("trae", trae if settings.trae_enabled else None, settings.trae_concurrency,
                              settings.trae_timeout, settings.trae_supports_vision,
                              CircuitBreaker(settings.trae_cooldown, threshold=settings.trae_failure_threshold))
        self.workbuddy = HttpSlots(
            "workbuddy", workbuddy if settings.workbuddy_enabled else None, settings.workbuddy_concurrency,
            settings.workbuddy_timeout, settings.workbuddy_supports_vision,
            CircuitBreaker(settings.workbuddy_cooldown, threshold=settings.workbuddy_failure_threshold),
        )
        self.repairs: Counter[str] = Counter()
        self.recorder = None
        self.metrics = Capacity()
        self.images = ImagePool(max(4, min(12, settings.workbuddy_concurrency)))
        self.listingo = HttpSlots(
            "workbuddy", listingo if settings.workbuddy_enabled and settings.listingo_workbuddy_key
            and settings.listingo_api_keys else None,
            settings.listingo_concurrency, settings.workbuddy_timeout, settings.workbuddy_supports_vision,
            CircuitBreaker(settings.ark_cooldown if settings.resilient_enabled else settings.workbuddy_cooldown,
                           threshold=max(3, settings.workbuddy_failure_threshold) if settings.resilient_enabled
                           else settings.workbuddy_failure_threshold),
        )
        self.model_blocks = {}
        self.transport_circuit = CircuitBreaker(settings.workbuddy_cooldown,
                                                threshold=settings.workbuddy_failure_threshold)
        self.transport_epoch = 0

    def notify_listingo(self, event):
        if self.recorder:
            self.recorder.emit("listingo", event)

    def capacity(self):
        status = self.status()
        result = {}
        for key, lane in (("workbuddy", self.workbuddy), ("trae", self.trae), ("listingo", self.listingo)):
            info = self._http_status(lane)
            dedicated = lane is self.listingo
            limit = min(lane.limit, self.workbuddy.limit) if dedicated else lane.limit
            available = info["available"]
            result[key] = dict(enabled=bool(lane.upstream), supports_vision=lane.supports_vision,
                               max_concurrency=lane.limit, effective_limit=limit if lane.upstream else 0,
                               in_flight=lane.running, available=available,
                               circuit=info["state"], last_error=info["last_error"],
                               recovery_at=time.time() + info["cooldown_seconds"]
                               if info["state"] == "open" else None)
        for vision, label in ((False, "text"), (True, "vision")):
            delay = self.model_blocks.get(self._model(vision), 0) - monotonic()
            result["listingo"][label + "_available"] = (0 if delay > 0 or (vision and not self.listingo.supports_vision)
                                                       else result["listingo"]["available"])
            result["listingo"][label + "_recovery_at"] = time.time() + delay if delay > 0 else None
        result["listingo"]["available"] = max(result["listingo"]["text_available"],
                                                result["listingo"]["vision_available"])
        result["web"] = dict(enabled=bool(self.profiles), supports_vision=True,
                             max_concurrency=status["l1_total_slots"], effective_limit=status["l1_total_slots"],
                             in_flight=status["l1_running_slots"], available=status["l1_available_slots"],
                             circuit=status["l1_state"], recovery_at=time.time() + status["l1_cooldown_seconds"]
                             if status["l1_cooldown_seconds"] else None)
        result["official"] = dict(enabled=self.settings.l2_active, supports_vision=True, max_concurrency=None,
                                  effective_limit=None, in_flight=self.metrics.running["official"], available=None,
                                  circuit=None, recovery_at=None)
        for key, item in result.items():
            item.update(self.metrics.snapshot(key))
        return {"channels": result, "gateway": self.metrics.snapshot("gateway"), "as_of": time.time()}

    def shared_free(self):
        if self.workbuddy.probing or self.transport_circuit.state == "open":
            return 0
        if self.transport_circuit.state == "half_open":
            return int(not self.workbuddy.running)
        return max(0, self.workbuddy.limit - self.workbuddy.running)

    def _model(self, vision):
        return ((self.settings.workbuddy_vision_model if vision else "")
                or self.settings.workbuddy_model).removeprefix("cn:")

    async def prepare(self, request, deadline, *, dedicated=False):
        if not request.has_images:
            return ()
        return await before_deadline(self.images.prepare(prepare_images, request,
                                     "workbuddy_busy" if dedicated else "gateway_busy"),
                                     deadline - monotonic(), "request_timeout")

    async def complete_listingo(self, request, deadline):
        # This path cannot construct an automatic candidate list.
        if request.model != "doubao-workbuddy-only":
            raise GatewayError(403, "model_not_allowed", "Model not allowed")
        return await self._http(self.listingo, request, None, deadline)

    def _http_status(self, lane: HttpSlots) -> dict:
        available = lane.available
        cooldown = lane.circuit.remaining_cooldown
        state = lane.circuit.state if lane.upstream else "disabled"
        if lane.name == "workbuddy" and lane.upstream:
            available = min(available, self.shared_free())
            cooldown = max(cooldown, self.transport_circuit.remaining_cooldown)
            if state == "closed" or (state == "half_open" and cooldown):
                state = self.transport_circuit.state if self.transport_circuit.state != "closed" else state
        return {
            "state": state,
            "slots": lane.limit if lane.upstream else 0,
            "running": lane.running,
            "available": available,
            "cooldown_seconds": round(cooldown, 2),
            "last_error": lane.last_error,
            "success": self.outcomes[f"{lane.name}_success"],
            "failure": self.outcomes[f"{lane.name}_failure"],
            "invalid_json": self.outcomes[f"{lane.name}_invalid_json"],
            "json_repairs": self.repairs[f"l1_{lane.name}"],
        }

    def status(self) -> dict:
        profiles = list(self.profiles.values())
        states = {profile.state for profile in profiles}
        if not profiles:
            state = "disabled"
        elif self.site_limited:
            state = "site_limited"
        elif states == {"closed"}:
            state = "closed"
        elif "closed" in states:
            state = "degraded"
        elif len(states) == 1:
            state = next(iter(states))
        else:
            state = "unavailable"
        return {
            "l1_state": state,
            "l1_busy": any(profile.running or profile.maintenance for profile in profiles),
            "l1_total_slots": sum(profile.limit for profile in profiles),
            "l1_running_slots": sum(profile.running for profile in profiles),
            "l1_available_slots": 0 if self.site_limited else sum(profile.available for profile in profiles),
            "l1_cooldown_seconds": round(max((p.circuit.remaining_cooldown for p in profiles), default=0), 2),
            "l1_last_error": self.last_l1_error,
            "profiles": [
                {
                    "id": profile.id,
                    "state": profile.state,
                    "slots": profile.limit,
                    "running": profile.running,
                    "available": 0 if self.site_limited else profile.available,
                    "maintenance": profile.maintenance,
                    "cooldown_seconds": round(profile.circuit.remaining_cooldown, 2),
                    "last_error": profile.last_error,
                }
                for profile in profiles
            ],
            "l2_configured": self.settings.l2_configured,
            "l2_fallback_enabled": self.settings.l2_fallback_enabled,
            "outcomes": dict(self.outcomes),
            "fallbacks": dict(self.fallbacks),
            "json_repairs": dict(self.repairs),
            "trae": self._http_status(self.trae),
            "workbuddy": self._http_status(self.workbuddy),
        }

    def _target(self, profile_id: str | None) -> ProfileSlots:
        if not self.profiles:
            raise GatewayError(503, "l1_disabled", "Web upstream is disabled")
        if profile_id is None:
            if len(self.profiles) != 1:
                raise GatewayError(400, "profile_required", "Select a profile ID")
            return next(iter(self.profiles.values()))
        if profile_id not in self.profiles:
            raise GatewayError(404, "profile_not_found", "Unknown profile ID")
        return self.profiles[profile_id]

    def _fail(self, profile: ProfileSlots, error: GatewayError, epoch: int) -> None:
        self.last_l1_error = error.code
        if isinstance(error, SiteLimited):
            self.site_limited = True
            self.site_epoch += 1
            profile.last_error = error.code
        elif epoch == profile.epoch or isinstance(error, NeedsLogin):
            profile.fail(error)

    async def pause(self, profile_id: str | None) -> None:
        profile = self._target(profile_id)
        if profile.running or profile.maintenance:
            raise GatewayError(409, "l1_busy", "Selected profile is currently busy")
        profile.paused = True
        profile.epoch += 1
        profile.maintenance = True
        try:
            await profile.web.close()
        finally:
            profile.maintenance = False

    async def reset(self, profile_id: str | None = None, *, site: bool = False) -> None:
        profile = self._target(profile_id)
        if profile.running or profile.maintenance:
            raise GatewayError(409, "l1_busy", "Selected profile is currently busy")
        if profile.rate_limited and profile.circuit.remaining_cooldown:
            raise GatewayError(429, "upstream_rate_limited", "Selected profile is still cooling down",
                               retry_after=math.ceil(profile.circuit.remaining_cooldown))
        profile.maintenance = True
        site_epoch = self.site_epoch
        try:
            await before_deadline(profile.web.probe(), self.settings.l1_timeout, "l1_timeout")
            profile.paused = False
            profile.rate_limited = False
            profile.epoch += 1
            profile.success()
            if site and site_epoch == self.site_epoch:
                self.site_limited = False
        except GatewayError as error:
            self._fail(profile, error, profile.epoch)
            raise
        finally:
            profile.maintenance = False

    async def complete(self, request: ChatRequest, images: tuple[PreparedImage, ...], deadline: float) -> Result:
        if request.model == RESILIENT:
            raise GatewayError(403, "model_not_allowed", "Private route only")
        if request.model == "doubao-official-only":
            return await self._official(request, deadline)
        if request.model == "doubao-web-only":
            return await self._web(request, images, deadline)
        lanes = {"l1_workbuddy": self.workbuddy, "l1_trae": self.trae}
        if request.model in {"doubao-trae-only", "doubao-workbuddy-only"}:
            lane = self.trae if request.model == "doubao-trae-only" else self.workbuddy
            if lane.upstream and images and not lane.supports_vision:
                raise GatewayError(400, f"{lane.name}_vision_unsupported", "Vision is disabled for this upstream")
            return await self._http(lane, request, images, deadline)

        policy = self.settings.routing_policy
        web_first = policy == "web_first" or (policy == "split_by_modality" and bool(images))
        if web_first:
            order = ("l1_web", "l1_workbuddy", "l1_trae")
        elif policy == "trae_first":
            order = ("l1_trae", "l1_web", "l1_workbuddy")
        elif policy == "workbuddy_first":
            order = ("l1_workbuddy", "l1_web", "l1_trae")
        else:
            order = ("l1_workbuddy", "l1_trae", "l1_web")
        candidates = []
        vision_skip = None
        for channel in order:
            if channel == "l1_web":
                if self.profiles:
                    candidates.append((channel, self.settings.l1_timeout))
                continue
            lane = lanes[channel]
            if lane.upstream:
                if not images or lane.supports_vision:
                    candidates.append((channel, lane.timeout))
                elif vision_skip is None:
                    vision_skip = f"{lane.name}_vision_unsupported"
        if self.settings.l2_active:
            candidates.append(("l2_official", self.settings.l2_timeout))
        if not candidates:
            if vision_skip:
                raise GatewayError(503, vision_skip, "No eligible upstream for images")
            raise GatewayError(503, "l1_disabled", "No upstream is enabled")

        reason = vision_skip if vision_skip and not web_first and candidates[0][0] == "l1_web" else "none"
        attempted = False
        last_error = None
        for index, (channel, _) in enumerate(candidates):
            reserve = sum(min(seconds, 30) for _, seconds in candidates[index + 1:])
            attempt_deadline = deadline - reserve
            if attempt_deadline <= monotonic():
                if reason == "none":
                    reason = "upstream_budget_exhausted"
                continue
            try:
                if channel == "l2_official" and reason != "none":
                    self.metrics.count("official", "paid_fallbacks")
                    self.metrics.count("gateway", "paid_fallbacks")
                if channel == "l1_web":
                    result = await self._web(request, images, attempt_deadline)
                elif channel in lanes:
                    result = await self._http(lanes[channel], request, images, attempt_deadline)
                else:
                    result = await self._official(request, attempt_deadline)
                if reason != "none":
                    self.fallbacks[reason] += 1
                    self.metrics.count("gateway", "fallbacks")
                    self.metrics.count(channel.removeprefix("l1_").removeprefix("l2_"), "fallbacks")
                    return Result(result.reply, result.upstream, reason, result.profile_id)
                return result
            except GatewayError as error:
                attempted = attempted or error.dispatched
                if error.code == "upstream_content_filtered" or error.status in {400, 413}:
                    error.dispatched = attempted
                    raise
                last_error = error
                if reason == "none":
                    reason = error.code
        if last_error is None:
            last_error = GatewayError(504, "request_timeout", "Gateway deadline exceeded")
        last_error.dispatched = attempted
        raise last_error

    def _validate(self, raw: UpstreamReply, request: ChatRequest, channel: str) -> UpstreamReply:
        try:
            reply = validate_reply(raw, request)
        except InvalidJSON:
            log_invalid_json(raw.content, channel)
            raise
        if reply.repair_kind:
            self.repairs[channel] += 1
            label = "listingo_shengsuanyun" if channel == "l3_shengsuanyun" else channel.removeprefix("l1_").removeprefix("l2_")
            self.metrics.count(label, "json_repairs")
        return reply

    async def _http(self, lane: HttpSlots, request: ChatRequest, images: tuple[PreparedImage, ...] | None,
                    deadline: float) -> Result:
        name = lane.name
        dedicated = lane is self.listingo
        labels = ("workbuddy", "listingo") if dedicated else (name,)
        self.metrics.count(name, "requests")
        if lane.upstream is None:
            if dedicated:
                self.notify_listingo("workbuddy_disabled")
            raise GatewayError(503, f"{name}_disabled", "HTTP upstream is disabled")
        vision = request.has_images if dedicated else bool(images)
        model = self._model(vision)
        if dedicated:
            if vision and not lane.supports_vision:
                raise GatewayError(400, "workbuddy_vision_unsupported", "Vision is disabled")
            remaining = self.model_blocks.get(model, 0) - monotonic()
            if remaining > 0:
                raise GatewayError(503, "workbuddy_model_unavailable", "Model unavailable",
                                   retry_after=math.ceil(remaining))
            if lane.circuit.login_required:
                raise GatewayError(502, "workbuddy_auth_error", "Dedicated credential unavailable")
        if name == "workbuddy" and self.transport_circuit.state == "open":
            raise GatewayError(503, "workbuddy_circuit_open", "WorkBuddy transport unavailable",
                               retry_after=max(1, math.ceil(self.transport_circuit.remaining_cooldown)))
        if not lane.available or (name == "workbuddy" and not self.shared_free()):
            if lane.circuit.state == "open" and not lane.probing:
                if dedicated and lane.last_error in {"workbuddy_quota_exhausted", "workbuddy_no_available_account"}:
                    raise GatewayError(429 if lane.last_error == "workbuddy_quota_exhausted" else 503,
                                       lane.last_error, "Dedicated channel paused",
                                       retry_after=max(1, math.ceil(lane.circuit.remaining_cooldown)))
                raise GatewayError(503, f"{name}_circuit_open", "HTTP upstream is cooling down",
                                   retry_after=max(1, math.ceil(lane.circuit.remaining_cooldown)))
            for label in labels:
                self.metrics.count(label, "busy")
            raise GatewayError(503, f"{name}_busy", "All available upstream slots are busy", retry_after=5)
        lane.running += 1
        transport_epoch = self.transport_epoch
        if dedicated:
            self.workbuddy.running += 1
        epoch = lane.epoch
        try:
            if dedicated:
                images = await self.prepare(request, deadline, dedicated=True)
                if (epoch != lane.epoch or transport_epoch != self.transport_epoch
                        or self.model_blocks.get(model, 0) > monotonic()):
                    raise GatewayError(503, "workbuddy_circuit_open", "Channel paused", retry_after=5)
            try:
                result = await self._dispatch_http(lane, request, images, deadline, labels, epoch, model)
            except GatewayError as error:
                if (name == "workbuddy" and transport_epoch == self.transport_epoch
                        and error.code == "workbuddy_network_error"):
                    self.transport_circuit.failure()
                    if self.transport_circuit.state == "open":
                        self.transport_epoch += 1
                raise
            if name == "workbuddy" and transport_epoch == self.transport_epoch:
                self.transport_circuit.success()
            return result
        finally:
            lane.running -= 1
            if dedicated:
                self.workbuddy.running -= 1

    async def _dispatch_http(self, lane, request, images, deadline, labels, epoch, model):
        name = lane.name
        dedicated = lane is self.listingo
        try:
            timeout = min(lane.timeout, deadline - monotonic())
            with self.metrics.attempt(*labels):
                try:
                    raw = await before_deadline(lane.upstream.complete(request, images), timeout, f"{name}_timeout")
                except GatewayError as error:
                    if dedicated and error.code == "workbuddy_first_content_timeout":
                        raise GatewayError(504, "workbuddy_timeout", "First content timed out") from None
                    raise
                reply = self._validate(raw, request, f"l1_{name}")
            if epoch == lane.epoch:
                lane.circuit.success()
                lane.last_error = None
                if dedicated:
                    self.notify_listingo("ok")
            if dedicated and reply.repair_kind:
                self.metrics.count("listingo", "json_repairs")
            self.outcomes[f"{name}_success"] += 1
            if name == "workbuddy" and self.recorder:
                self.recorder.emit("wb", "ok", "dedicated" if dedicated else "")
            return Result(reply, f"l1_{name}")
        except GatewayError as error:
            if dedicated:
                self.notify_listingo(error.code)
            if name == "workbuddy" and self.recorder:
                self.recorder.emit("wb", error.code, "dedicated" if dedicated else "")
            error.dispatched = True
            self.outcomes[f"{name}_failure"] += 1
            if isinstance(error, InvalidJSON):
                self.outcomes[f"{name}_invalid_json"] += 1
            if epoch == lane.epoch:
                lane.last_error = error.code
                if dedicated and error.code == "workbuddy_auth_error":
                    lane.circuit.require_login()
                    lane.epoch += 1
                elif (dedicated and (not self.settings.resilient_enabled or isinstance(error, CredentialRejected))
                      and error.code in {"workbuddy_quota_exhausted", "workbuddy_no_available_account"}):
                    lane.circuit.failure(force_open=True)
                    if error.retry_after:
                        lane.circuit.open_until = monotonic() + error.retry_after
                    lane.epoch += 1
                elif dedicated and error.code == "workbuddy_model_unavailable":
                    self.model_blocks[model] = monotonic() + (error.retry_after or self.settings.workbuddy_cooldown)
                # A pool cooldown, key quota or malformed answer is not a service outage.
                elif dedicated and error.code not in {"workbuddy_network_error", "workbuddy_timeout",
                                                      "workbuddy_unavailable"}:
                    lane.circuit.success()
                elif error.code not in {"invalid_json", "upstream_content_filtered", "workbuddy_busy",
                                        f"{name}_request_rejected", "workbuddy_model_unavailable"}:
                    lane.circuit.failure()
                    if lane.circuit.state == "open":
                        lane.epoch += 1
                        if dedicated:
                            self.notify_listingo("workbuddy_circuit_open")
            raise

    async def probe_http(self, lane: HttpSlots) -> None:
        if lane.upstream is None:
            raise GatewayError(503, f"{lane.name}_disabled", "HTTP upstream is disabled")
        if lane.running or lane.probing:
            raise GatewayError(409, f"{lane.name}_busy", "HTTP upstream is currently busy")
        lane.probing = True
        self.metrics.count(lane.name, "probes")
        try:
            await before_deadline(lane.upstream.probe(), lane.timeout, f"{lane.name}_timeout")
            if lane is self.workbuddy:
                self.transport_circuit.success()
            lane.circuit.success()
            lane.last_error = None
        except GatewayError as error:
            lane.last_error = error.code
            raise
        finally:
            lane.probing = False

    async def _web(self, request: ChatRequest, images: tuple[PreparedImage, ...], deadline: float) -> Result:
        self.metrics.count("web", "requests")
        if not self.profiles:
            raise GatewayError(503, "l1_disabled", "Web upstream is disabled")
        if self.site_limited:
            raise SiteLimited()

        profile = next((candidate for candidate in self.order if candidate.available), None)
        if profile is None:
            states = {candidate.state for candidate in self.order}
            if states & {"closed", "half_open"}:
                self.outcomes["l1_busy"] += 1
                self.metrics.count("web", "busy")
                raise GatewayError(503, "l1_busy", "All available web slots are busy", retry_after=5)
            if states == {"needs_login"}:
                raise NeedsLogin()
            if states == {"rate_limited"}:
                raise RateLimited()
            raise GatewayError(503, "l1_unavailable", "No web profile is available")

        # Reserve synchronously before the first await. In-flight responses
        # from an earlier generation cannot reset this profile's circuit.
        self.order.remove(profile)
        self.order.append(profile)
        profile.running += 1
        epoch = profile.epoch
        try:
            timeout = min(self.settings.l1_timeout, deadline - monotonic())
            with self.metrics.attempt("web"):
                raw = await before_deadline(profile.web.complete(request, images), timeout, "l1_timeout")
                reply = self._validate(raw, request, "l1_web")
            if epoch == profile.epoch:
                profile.success()
            self.outcomes["l1_success"] += 1
            return Result(reply, "l1_web", profile_id=profile.id)
        except GatewayError as error:
            error.dispatched = True
            self.outcomes["l1_failure"] += 1
            self._fail(profile, error, epoch)
            raise
        finally:
            profile.running -= 1

    async def _official(self, request: ChatRequest, deadline: float) -> Result:
        self.metrics.count("official", "requests")
        if not self.settings.l2_active:
            code = "l2_unconfigured" if self.settings.l2_fallback_enabled else "l2_disabled"
            raise GatewayError(503, code, "Official upstream is unavailable")
        try:
            timeout = min(self.settings.l2_timeout, deadline - monotonic())
            with self.metrics.attempt("official"):
                raw = await before_deadline(self.l2.complete(request), timeout, "l2_timeout")
                reply = self._validate(raw, request, "l2_official")
            self.outcomes["l2_success"] += 1
            return Result(reply, "l2_official")
        except GatewayError as error:
            error.dispatched = True
            self.outcomes["l2_failure"] += 1
            raise
