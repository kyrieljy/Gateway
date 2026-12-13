"""Dedicated Listingo ordinary requests only. Never enter the general candidate chain."""
import asyncio
import hashlib
import math
import time

from .ark_budget import ArkBudget
from .errors import CredentialRejected, GatewayError, UnsentTimeout
from .pool_health import read_pool
from .router import Result, before_deadline
from .schemas import RESILIENT

RATE_WAIT = 60
REASONS = frozenset({
    "workbuddy_quota_exhausted", "workbuddy_auth_error", "workbuddy_no_available_account",
    "workbuddy_circuit_open", "workbuddy_rate_limited", "workbuddy_connect_timeout",
})


def authorized(settings, token):
    return (settings.ark_enabled and bool(settings.listingo_workbuddy_key) and settings.workbuddy_enabled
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
    def __init__(self, router):
        self.router = router
        self.settings = router.settings
        self.budget = ArkBudget(self.settings)
        self.running = 0
        self.uncertain = {}

    async def capacity(self):
        budget = await asyncio.to_thread(self.budget.status)
        s = self.settings
        enabled = bool(s.l2_active and budget["known"] and any(
            authorized(s, key.encode()) for key in s.listingo_api_keys))
        pools = {}
        if enabled:
            for vision, label in ((False, "text"), (True, "vision")):
                if vision and not s.workbuddy_supports_vision:
                    continue
                pools[label] = await asyncio.to_thread(read_pool, s.monitor_db, s.listingo_workbuddy_key,
                                                       self.router._model(vision))
        verified = any(v.get("state") not in (None, "unknown") for v in pools.values())
        return dict(enabled=enabled, max_concurrency=s.ark_concurrency, in_flight=self.running,
                    available=s.ark_concurrency - self.running if verified and budget["remaining_cny"] else 0,
                    budget=budget, pool_evidence=pools, **self.router.metrics.snapshot("listingo_ark"))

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
            if error.code == "workbuddy_timeout" and not isinstance(error, UnsentTimeout):
                # Same tenant and body, including retries with a new HTTP request ID.
                self.uncertain[key] = (time.monotonic() + 225, 504, error.code)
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

        try:
            return await self.paid(chat, reason, deadline, request_id)
        except GatewayError as error:
            if error.dispatched and error.code == "ark_unavailable":
                self.uncertain[key] = (time.monotonic() + 225, 503, error.code)
                error.retry_after = 225
            router.metrics.count("listingo_ark", "rejected" if not error.dispatched else "failed")
            if error.code != "ark_busy":
                router.notify_listingo(error.code)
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
        refresh_by = min(deadline - self.settings.l2_timeout, time.monotonic() + 4)
        while True:
            pool = await asyncio.to_thread(read_pool, self.settings.monitor_db,
                                           self.settings.listingo_workbuddy_key, model)
            if (not pool or pool["state"] != "ready" or pool["at"] >= start
                    or isinstance(error, UnsentTimeout) or error.code == "workbuddy_circuit_open"
                    or time.monotonic() >= refresh_by):
                break
            # A rejected request can itself put the last account into cooldown.
            # Wait only for the monitor's next snapshot, with no inference slot held.
            await asyncio.sleep(.25)
        return classify_failure(error, pool, service, time.time())

    async def paid(self, chat, reason, deadline, request_id):
        s, router = self.settings, self.router
        if reason not in REASONS or not s.ark_enabled or not s.l2_active or not self.budget.configured:
            raise GatewayError(503, "ark_disabled", "Failover disabled or price unknown")
        if self.running >= s.ark_concurrency:
            raise GatewayError(503, "ark_busy", "Failover at capacity", retry_after=5)
        self.running += 1
        try:
            # A circuit can reject before the WorkBuddy lane decodes images.
            if reason == "workbuddy_circuit_open":
                await router.prepare(chat, deadline, dedicated=True)
                if (router.listingo.circuit.state != "open" and router.transport_circuit.state != "open"):
                    raise GatewayError(503, "workbuddy_busy", "Channel state changed", retry_after=5)
            if deadline - time.monotonic() < s.l2_timeout:
                raise GatewayError(504, "request_timeout", "Insufficient remaining time for failover")
            outputs = chat.max_tokens or s.ark_output_bound
            trace = hashlib.sha256(request_id.encode()).hexdigest()[:16]
            ticket, committed = await asyncio.to_thread(self.budget.reserve, trace, reason, outputs)
            if committed * 5 >= self.budget.daily * 4:
                router.notify_listingo("ark_budget_warning")
            if time.monotonic() >= deadline:
                await asyncio.to_thread(self.budget.release_unsent, ticket)
                raise GatewayError(504, "request_timeout", "Failover deadline exceeded")
            request = chat.model_copy(update={"max_tokens": outputs})
            for channel in ("listingo", "official", "gateway", "listingo_ark"):
                router.metrics.count(channel, "paid_fallbacks")
            router.metrics.count("listingo_ark", reason)
            router.notify_listingo("ark_started")
            try:
                with router.metrics.attempt("listingo_ark", "official"):
                    raw = await before_deadline(router.l2.complete(request),
                                                min(s.l2_timeout, deadline - time.monotonic()), "l2_timeout")
                    if not await asyncio.to_thread(self.budget.settle, ticket, raw.usage, outputs):
                        router.notify_listingo("ark_unsettled")
                    reply = router._validate(raw, chat, "l2_official")
            except GatewayError as exc:
                if exc.code in {"invalid_json", "upstream_content_filtered"}:
                    exc.dispatched = True
                    raise
                error = GatewayError(503, "ark_unavailable", "Failover request failed")
                error.dispatched = True
                raise error from None
            router.fallbacks[reason] += 1
            router.metrics.count("listingo", "fallbacks")
            router.metrics.count("gateway", "fallbacks")
            return Result(reply, "l2_official", reason)
        finally:
            self.running -= 1
