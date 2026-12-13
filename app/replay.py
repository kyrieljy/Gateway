import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from time import monotonic

from .errors import GatewayError
from .router import Result

REPLAY_SECONDS = 120
MAX_ENTRIES = 64
MAX_CACHED_REPLY_CHARS = 256 * 1024


@dataclass
class Entry:
    task: asyncio.Task[Result] | None
    expires: float = float("inf")
    result: Result | None = None
    error: tuple[int, str, str, int | None] | None = None


class ReplayWindow:
    """Share in-flight work and absorb immediate retries to the browser."""

    def __init__(self):
        self.entries: dict[bytes, Entry] = {}

    async def run(self, key: bytes, complete: Callable[[], Coroutine], *,
                  cache_errors: bool = True, on_reuse=None) -> tuple[Result, bool]:
        now = monotonic()
        for old_key, entry in list(self.entries.items()):
            if entry.expires <= now:
                del self.entries[old_key]

        current = self.entries.get(key)
        if current is not None:
            if on_reuse:
                on_reuse("merged" if current.task is not None else "cached")
            if current.task is not None:
                return await asyncio.shield(current.task), True
            if current.error is not None:
                status, code, message, retry_after = current.error
                raise GatewayError(status, code, message, retry_after=retry_after)
            assert current.result is not None
            return current.result, True

        if len(self.entries) >= MAX_ENTRIES:
            finished = next((item for item, entry in self.entries.items() if entry.task is None), None)
            if finished is None:
                if not cache_errors:
                    raise GatewayError(503, "workbuddy_busy", "Gateway is busy", retry_after=5)
                raise GatewayError(503, "too_many_requests", "Gateway has too many in-flight requests")
            del self.entries[finished]

        task = asyncio.create_task(complete())
        entry = Entry(task)
        self.entries[key] = entry
        task.add_done_callback(lambda finished: self._finished(entry, finished, cache_errors))
        # A disconnected caller can still retrieve the original result. Only
        # the upstream deadline or gateway shutdown ends the shared work.
        return await asyncio.shield(task), False

    @staticmethod
    def _finished(entry: Entry, task: asyncio.Task[Result], cache_errors: bool = True) -> None:
        entry.task = None
        now = monotonic()
        entry.expires = now
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            result = task.result()
            # Paid failover is shared in flight only. Recheck health and budget on later calls.
            if not cache_errors and result.upstream in {"l2_official", "l3_shengsuanyun"}:
                return
            if len(result.reply.content) <= MAX_CACHED_REPLY_CHARS:
                entry.result = result
                entry.expires = now + REPLAY_SECONDS
        elif cache_errors and isinstance(error, GatewayError) and error.dispatched:
            entry.error = (error.status, error.code, str(error), error.retry_after)
            entry.expires = now + REPLAY_SECONDS

    async def close(self) -> None:
        tasks = [entry.task for entry in self.entries.values() if entry.task is not None and not entry.task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.entries.clear()
