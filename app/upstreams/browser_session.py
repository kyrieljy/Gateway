import asyncio
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Protocol

from playwright.async_api import BrowserContext, Error as BrowserError, async_playwright

from .profile import profile_lease


class BrowserSession(Protocol):
    async def start(self) -> BrowserContext: ...
    async def close(self) -> None: ...


class PersistentBrowserSession:
    def __init__(self, profile: Path, *, headless: bool, channel: str | None):
        self.profile = profile
        self.headless = headless
        self.channel = channel
        self._lock = asyncio.Lock()
        self._context: BrowserContext | None = None
        self._resources: AsyncExitStack | None = None

    async def start(self) -> BrowserContext:
        async with self._lock:
            if self._context is not None:
                return self._context
            await self._close_locked()
            async with AsyncExitStack() as stack:
                stack.enter_context(profile_lease(self.profile))
                playwright = await stack.enter_async_context(async_playwright())
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=self.profile, headless=self.headless, channel=self.channel,
                    timeout=10_000, accept_downloads=False,
                )
                stack.push_async_callback(self._close_context, context)
                self._resources = stack.pop_all()
                self._context = context
                context.on("close", lambda _: self._forget(context))
                return context

    def _forget(self, context: BrowserContext) -> None:
        if self._context is context:
            self._context = None

    @staticmethod
    async def _close_context(context: BrowserContext) -> None:
        with suppress(BrowserError):
            await context.close()

    async def _close_locked(self) -> None:
        resources, self._resources = self._resources, None
        self._context = None
        if resources is not None:
            await resources.aclose()

    async def close(self) -> None:
        async with self._lock:
            await self._close_locked()
