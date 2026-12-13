"""Dedicated Listingo ordinary requests only. Never enter the general candidate chain."""
import asyncio
import hashlib
import math
import time
from contextlib import contextmanager

from .ark_budget import UNIT, ArkBudget, LedgerError, ShengsuanyunBudget
from .circuit_breaker import CircuitBreaker
from .errors import CredentialRejected, GatewayError, UnsentTimeout
from .pool_health import read_pool
from .router import Result, before_deadline
from .schemas import RESILIENT

RATE_WAIT = 60
REASONS = frozenset({
    "workbuddy_quota_exhausted", "workbuddy_auth_error", "workbuddy_no_available_account",
    "workbuddy_circuit_open", "workbuddy_rate_limited", "workbuddy_connect_timeout",
})


L3_REASONS = frozenset({
    "ark_connect_timeout", "ark_circuit_open", "ark_budget_exhausted", "ark_disabled", "ark_auth_error",
})


def authorized(settings, token):
    return (settings.resilient_enabled and bool(settings.listingo_workbuddy_key) and settings.workbuddy_enabled
            and hashlib.sha256(token).hexdigest() in settings.ark_clients)


def classify_failure(error, pool, service_open, now):
    """Never infer group exhaustion from a key error or a generic 503."""
    if isinstance(error, CredentialRejected) or not pool:
        return None
    state = pool.get("state")
    if state not in {"ready", "empty", "auth", "limited", "unavailable"}:
        return None
    if isinstance(error, UnsentTimeout):
        return "workbuddy_connect_timeout"
    if error.code == "workbuddy_circuit_open" and service_open:
        return "workbuddy_circuit_open"
    if error.code not in {"workbuddy_rate_limited", "workbuddy_no_available_account",
                          "workbuddy_quota_exhausted"}:
        return None
    if state == "limited":
        until, since = pool.get("until"), pool.get("since")
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (until, since)):
            return None
        if since <= now < until:
            if now - since >= RATE_WAIT or until - now > RATE_WAIT:
                return "workbuddy_rate_limited"
            raise GatewayError(429, "workbuddy_rate_limited", "Authorized pool is cooling down",
                               retry_after=max(1, math.ceil(min(until, since + RATE_WAIT) - now)))
    if error.code == "workbuddy_rate_limited":
        return None
    return {"empty": "workbuddy_quota_exhausted", "auth": "workbuddy_auth_error",
            "unavailable": "workbuddy_no_available_account"}.get(state)


class Failover:
    def __init__(self, router, ssy):
        self.router = router
        self.settings = router.settings
        self.budget = ArkBudget(self.settings)
        self.running = 0
        self.ssy = ssy
        self.ssy_budget = ShengsuanyunBudget(self.settings)
        self.ssy_running = 0
        self.global_limit = min(12, self.settings.listingo_concurrency)
        self.ark_circuit = CircuitBreaker(60, threshold=3)
        self.last_outcome = {"ark": None, "shengsuanyun": None}
        self.last_attempt_at = {"ark": None, "shengsuanyun": None}
        self.uncertain = {}

    @contextmanager
    def slot(self, resilient):
        metrics = self.router.metrics
        if metrics.running["listingo_global"] >= self.global_limit:
            code = "workbuddy_busy"
            if resilient and self.running == self.global_limit:
                code = "ark_busy"
            elif resilient and self.ssy_running == self.global_limit:
                code = "shengsuanyun_busy"
            metrics.count("listingo_global", "busy")
            raise GatewayError(503, code, "Listingo at capacity", retry_after=5)
        with metrics.attempt("listingo_global"):
            yield

    async def capacity(self, channels):
        s, metrics = self.settings, self.router.metrics
        approved = any(authorized(s, key.encode()) for key in s.listingo_api_keys)
        pools = {}
        if approved and s.monitor_db:
            for vision, label in ((False, "text"), (True, "vision")):
                if vision and not s.workbuddy_supports_vision:
                    continue
                pools[label] = await asyncio.to_thread(read_pool, s.monitor_db, s.listingo_workbuddy_key,
                                                       self.router._model(vision))
        verified = any(v.get("state") not in (None, "unknown") for v in pools.values())
        ark, ssy = await asyncio.gather(asyncio.to_thread(self.budget.status),
                                        asyncio.to_thread(self.ssy_budget.status))
        running = metrics.running["listingo_global"]
        free = self.global_limit - running
        channels["listingo_global"] = dict(max_concurrency=self.global_limit, in_flight=running,
                                           available=free, **metrics.snapshot("listingo_global"))
        for field in ("available", "text_available", "vision_available"):
            channels["listingo"][field] = min(channels["listingo"][field], free)
        for provider, active, budget, limit, used in (
            ("ark", s.ark_enabled and s.l2_active, ark, s.ark_concurrency, self.running),
            ("shengsuanyun", s.ssy_enabled and bool(s.ssy_key), ssy, s.ssy_concurrency, self.ssy_running),
        ):
            name = "listingo_" + provider
            enabled = approved and active and budget["known"]
            ledger = self.budget if provider == "ark" else self.ssy_budget
            minimum = (ledger.inputs * ledger.input_rate + ledger.output_rate) / UNIT
            funded = enabled and budget["remaining_cny"] >= minimum
            available = min(limit - used, free) if funded and verified else 0
            if provider == "ark" and self.ark_circuit.state != "closed":
                available = min(available, int(self.ark_circuit.state == "half_open" and not used))
            health = {None: "unknown", "ok": "healthy"}.get(self.last_outcome[provider], "degraded")
            channels[name] = dict(enabled=enabled, max_concurrency=limit, in_flight=used, available=available,
                                  health=health if enabled else "disabled", last_attempt_at=self.last_attempt_at[provider],
                                  last_outcome=self.last_outcome[provider], budget=budget, pool_evidence=pools,
                                  **metrics.snapshot(name))
        channels["listingo_ark"].update(circuit=self.ark_circuit.state,
                                        cooldown_seconds=self.ark_circuit.remaining_cooldown)

    async def complete(self, chat, deadline, token, key, request_id):
        if chat.model != RESILIENT or not authorized(self.settings, token):
            raise GatewayError(403, "model_not_allowed", "Private route only")
        router = self.router
        now = time.monotonic()
        self.uncertain = {k: guard for k, guard in self.uncertain.items() if guard[0] > now}
        if key in self.uncertain:
            end, status, code = self.uncertain[key]
            raise GatewayError(status, code, "Previous execution status unknown", retry_after=math.ceil(end - now))
        try:
            return await router._http(router.listingo, chat, None, deadline)
        except GatewayError as error:
            if (error.code in {"workbuddy_timeout", "workbuddy_network_error", "workbuddy_unavailable",
                               "workbuddy_invalid_response", "workbuddy_response_too_large"}
                    and not isinstance(error, UnsentTimeout)):
                # Same tenant and body, including retries with a new HTTP request ID.
                self.uncertain[key] = (time.monotonic() + 225, error.status, error.code)
                error.retry_after = 225
                raise
            if (isinstance(error, CredentialRejected) or error.code not in REASONS | {"workbuddy_timeout"}
                    or (not error.dispatched and error.code != "workbuddy_circuit_open")):
                raise
            reason = await self.reason(error, chat, deadline)
            if not reason:
                if error.code == "workbuddy_rate_limited":
                    error.retry_after = min(RATE_WAIT, error.retry_after or 30)
                raise

        # An open WorkBuddy circuit can reject before image decoding.
        if reason == "workbuddy_circuit_open":
            await router.prepare(chat, deadline, dedicated=True)
            if router.listingo.circuit.state != "open" and router.transport_circuit.state != "open":
                raise GatewayError(503, "workbuddy_busy", "Channel state changed", retry_after=5)

        trace = hashlib.sha256(request_id.encode()).hexdigest()[:16]
        try:
            try:
                return await self.ark_attempt(chat, reason, deadline, trace)
            except GatewayError as error:
                if error.code != "ark_busy":
                    router.notify_listingo(error.code)
                if (not self.settings.ssy_enabled or error.dispatched or error.code not in L3_REASONS
                        or isinstance(error, LedgerError)):
                    raise
                cause = error.code
            return await self.ssy_attempt(chat, cause, reason, deadline, trace)
        except GatewayError as error:
            if error.dispatched and error.code in {"ark_unavailable", "shengsuanyun_failed"}:
                self.uncertain[key] = (time.monotonic() + 225, 503, error.code)
                error.retry_after = 225
            raise

    async def reason(self, error, chat, deadline):
        lane = self.router.listingo
        service = (lane.circuit.state == "open" and lane.last_error in {
            "workbuddy_timeout", "workbuddy_unavailable", "workbuddy_network_error"
        }) or (self.router.transport_circuit.state == "open"
               and self.router.transport_circuit.failures >= 3)
        model = self.router._model(chat.has_images)
        if not self.settings.monitor_db:
            return None
        start = time.time()
        s = self.settings
        timeout = s.l2_timeout if s.ark_enabled and s.l2_active else s.ssy_timeout
        refresh_by = min(deadline - timeout, time.monotonic() + 4)
        while True:
            pool = await asyncio.to_thread(read_pool, self.settings.monitor_db,
                                           self.settings.listingo_workbuddy_key, model)
            if (not pool or pool["state"] != "ready" or pool["at"] >= start
                    or isinstance(error, UnsentTimeout) or error.code == "workbuddy_circuit_open"
                    or time.monotonic() >= refresh_by):
                break
            # A rejected request can itself put the last account into cooldown.
            # Only the global request slot is held while waiting for evidence.
            await asyncio.sleep(.25)
        return classify_failure(error, pool, service, time.time())

    async def ark_attempt(self, chat, reason, deadline, trace):
        s = self.settings
        if not s.ark_enabled or not s.l2_active or not self.budget.configured:
            raise GatewayError(503, "ark_disabled", "Ark disabled or price unknown")
        circuit = self.ark_circuit
        if circuit.state == "open":
            raise GatewayError(503, "ark_circuit_open", "Ark cooling down")
        if self.running >= s.ark_concurrency or (circuit.state == "half_open" and self.running):
            raise GatewayError(503, "ark_busy", "Ark at capacity", retry_after=5)
        self.running += 1
        try:
            return await self.paid(chat, reason, deadline, trace, self.budget, self.router.l2, s.l2_timeout)
        finally:
            self.running -= 1

    async def ssy_attempt(self, chat, cause, wb_reason, deadline, trace):
        s = self.settings
        if not s.ssy_key or not self.ssy_budget.configured:
            self.router.notify_listingo("shengsuanyun_disabled")
            raise GatewayError(503, "shengsuanyun_disabled", "Shengsuanyun disabled or price unknown")
        if self.ssy_running >= s.ssy_concurrency:
            raise GatewayError(503, "shengsuanyun_busy", "Shengsuanyun at capacity", retry_after=5)
        self.ssy_running += 1
        try:
            return await self.paid(chat, cause, deadline, trace, self.ssy_budget, self.ssy, s.ssy_timeout,
                                   wb_reason=wb_reason)
        except GatewayError as error:
            if error.code.startswith("shengsuanyun_"):
                self.router.notify_listingo(error.code)
            elif error.dispatched:
                self.router.notify_listingo("shengsuanyun_failed")
            raise
        finally:
            self.ssy_running -= 1

    async def paid(self, chat, reason, deadline, trace, budget, upstream, timeout, *, wb_reason=None):
        router, provider = self.router, budget.provider
        ark = provider == "ark"
        route = "l2_official" if ark else "l3_shengsuanyun"
        channel = "listingo_" + provider
        if deadline - time.monotonic() < timeout:
            raise GatewayError(504, "request_timeout", "Insufficient remaining time for failover")
        outputs = chat.max_tokens or budget.outputs
        try:
            ticket, committed = await asyncio.to_thread(budget.reserve, trace, reason, outputs,
                                                         wb_reason=wb_reason)
        except GatewayError:
            router.metrics.count(channel, "rejected")
            raise
        if deadline - time.monotonic() < timeout or (ark and self.ark_circuit.state == "open"):
            if not await asyncio.to_thread(budget.release_unsent, ticket):
                router.notify_listingo(provider + "_unsettled")
                raise LedgerError(503, provider + "_disabled", "Reservation release failed")
            if deadline - time.monotonic() < timeout:
                raise GatewayError(504, "request_timeout", "Failover deadline exceeded")
            raise GatewayError(503, "ark_circuit_open", "Ark cooling down")

        request = chat.model_copy(update={"max_tokens": outputs})
        labels = (channel, "official") if ark else (channel,)
        for label in ("listingo", "gateway", *labels):
            router.metrics.count(label, "paid_fallbacks")
        router.metrics.count(channel, "requests")
        router.metrics.count(channel, reason)
        if committed * 5 >= budget.daily * 4:
            router.notify_listingo(provider + "_budget_warning")
        elif not ark:
            router.notify_listingo("shengsuanyun_budget_ok")
        router.notify_listingo(provider + "_started")
        self.last_attempt_at[provider] = time.time()
        try:
            with router.metrics.attempt(*labels):
                raw = await before_deadline(upstream.complete(request), timeout, provider + "_timeout")
                if ark and self.ark_circuit.state != "open":
                    self.ark_circuit.success()
                if not await asyncio.to_thread(budget.settle, ticket, raw.usage, outputs):
                    router.notify_listingo(provider + "_unsettled")
                reply = router._validate(raw, chat, route)
        except GatewayError as exc:
            router.metrics.count(channel, "failed")
            self.last_outcome[provider] = exc.code
            if isinstance(exc, (UnsentTimeout, CredentialRejected)):
                if ark and self.settings.ssy_enabled and self.ark_circuit.state != "open":
                    if isinstance(exc, UnsentTimeout):
                        self.ark_circuit.failure()
                    else:
                        self.ark_circuit.success()
                if not await asyncio.to_thread(budget.release_unsent, ticket):
                    router.notify_listingo(provider + "_unsettled")
                    raise LedgerError(503, provider + "_disabled", "Reservation release failed") from None
                if ark and self.settings.ssy_enabled:
                    code = "ark_connect_timeout" if isinstance(exc, UnsentTimeout) else "ark_auth_error"
                    raise GatewayError(503, code, "Ark did not execute") from None
                code = "ark_unavailable" if ark else "shengsuanyun_failed"
                raise GatewayError(503, code, "Paid provider did not execute") from None
            if ark and self.ark_circuit.state != "open":
                self.ark_circuit.success()
            if exc.code in {"invalid_json", "upstream_content_filtered"}:
                exc.dispatched = True
                raise
            code = "ark_unavailable" if ark else "shengsuanyun_failed"
            error = GatewayError(503, code, "Paid execution status unknown")
            error.dispatched = True
            raise error from None
        self.last_outcome[provider] = "ok"
        router.notify_listingo(provider + "_ok")
        router.fallbacks[reason] += 1
        router.metrics.count("listingo", "fallbacks")
        router.metrics.count("gateway", "fallbacks")
        return Result(reply, route, reason)
