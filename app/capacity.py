"""Single-worker counters. Only categorical values and millisecond histograms are retained."""
import asyncio
import math
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field

from .errors import GatewayError


@dataclass
class Bucket:
    counts: Counter = field(default_factory=Counter)
    latency: Counter = field(default_factory=Counter)

    def summary(self):
        n = self.counts["executions"]
        percentiles = {}
        for p in (50, 90, 95):
            remaining = math.ceil(n * p / 100)
            value = None
            for ms, count in sorted(self.latency.items()):
                remaining -= count
                if remaining <= 0:
                    value = ms
                    break
            percentiles[f"p{p}_ms"] = value
        return {**self.counts, **percentiles, "requests": self.counts["requests"],
                "executions": n, "successes": self.counts["successes"],
                "success_rate": round(self.counts["successes"] / n, 5) if n else None,
                "paid_fallbacks": self.counts["paid_fallbacks"],
                "fallbacks": self.counts["fallbacks"], "probes": self.counts["probes"],
                "timeout": self.counts["timeout"], "auth_error": self.counts["auth_error"],
                "invalid_json": self.counts["invalid_json"],
                "rate_limit_rate": round(self.counts["rate_limited"] / n, 5) if n else None,
                "rate_limited": self.counts["rate_limited"], "busy": self.counts["busy"],
                "merged": self.counts["merged"], "cached": self.counts["cached"],
                "json_repairs": self.counts["json_repairs"]}


class Capacity:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.windows = {}
        self.running = Counter()
        self.peak = Counter()
        self.paid = Counter()
        self.execution_seconds = Counter()

    def _minutes(self, name):
        current = int(self.clock() // 60)
        data = self.windows.setdefault(name, {})
        for minute in list(data):
            if not current - 59 <= minute <= current:
                del data[minute]
        data.setdefault(current, Bucket())
        return data

    def count(self, name, event):
        data = self._minutes(name)
        data[max(data)].counts[event] += 1
        if event == "paid_fallbacks":
            self.paid[name] += 1

    @contextmanager
    def attempt(self, *names):
        start = time.monotonic()
        for name in names:
            self.running[name] += 1
            self.peak[name] = max(self.peak[name], self.running[name])
        outcome = "cancelled"
        try:
            yield
            outcome = "successes"
        except GatewayError as error:
            outcome = error.code.removeprefix("workbuddy_").removeprefix("trae_").removeprefix("l2_")
            if outcome == "upstream_rate_limited":
                outcome = "rate_limited"
            raise
        finally:
            elapsed = time.monotonic() - start
            ms = round(elapsed * 1000)
            for name in names:
                self.execution_seconds[name] += elapsed
                self.running[name] -= 1
                data = self._minutes(name)
                bucket = data[max(data)]
                bucket.counts["executions"] += 1
                bucket.counts[outcome] += 1
                bucket.latency[ms] += 1

    def snapshot(self, name):
        total = Bucket()
        minutes = []
        for minute, bucket in sorted(self._minutes(name).items()):
            minutes.append({"start": minute * 60, **bucket.summary()})
            total.counts.update(bucket.counts)
            total.latency.update(bucket.latency)
        return {"minutes": minutes, "last_hour": total.summary(),
                "executing": self.running[name], "peak_executing": self.peak[name],
                "paid_fallbacks": self.paid[name]}


class ImagePool:
    """Keep a permit until the thread actually ends, including after caller cancellation."""
    def __init__(self, limit):
        self.limit = limit
        self.active = 0
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="image")

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)

    async def prepare(self, function, chat, busy):
        if self.active >= self.limit:
            raise GatewayError(503, busy, "Image processing is busy", retry_after=5)
        self.active += 1
        future = asyncio.get_running_loop().run_in_executor(self.executor, function, chat)
        future.add_done_callback(self._release)
        return await asyncio.shield(future)

    def _release(self, future):
        self.active -= 1
        if not future.cancelled():
            future.exception()
