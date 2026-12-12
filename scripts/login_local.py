"""Open the dedicated profile for manual login, then persist it on exit."""

import argparse
import asyncio
import os
import threading
from contextlib import suppress
from pathlib import Path

from dotenv import load_dotenv
from playwright.async_api import Error as BrowserError
from playwright.async_api import async_playwright

from app.config import ProfileConfig, load_profiles
from app.errors import GatewayError
from app.upstreams.l1_doubao_web import DOUBAO_HOME
from app.upstreams.profile import profile_lease


async def wait_for_manual_login(context) -> None:
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    context.on("close", lambda _: finished.set())

    def wait_for_enter() -> None:
        try:
            input("Complete login in Chromium, then close its window or press Enter here. ")
        except EOFError:
            return
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(finished.set)

    # A visible Chromium window may be used without access to the console.
    # A daemon reader lets the process exit when the window closes first.
    threading.Thread(target=wait_for_enter, daemon=True).start()
    await finished.wait()


async def login(profile_id: str | None, profiles_file: Path | None) -> None:
    load_dotenv()
    if os.getenv("L1_WEB_AUTHORIZED", "false").lower() not in {"1", "true"}:
        raise SystemExit("Confirm permitted use and set L1_WEB_AUTHORIZED=true before opening the profile.")
    path = profiles_file or os.getenv("L1_PROFILES_FILE")
    profiles = (
        load_profiles(Path(path)) if path
        else (ProfileConfig("default", Path(os.getenv("L1_PROFILE_DIR", "data/browser_profile"))),)
    )
    if profile_id is None and len(profiles) != 1:
        raise SystemExit("Select a profile with --profile-id")
    profile = next((item for item in profiles if profile_id is None or item.id == profile_id), None)
    if profile is None:
        raise SystemExit("Unknown profile ID")
    try:
        with profile_lease(profile.directory):
            async with async_playwright() as playwright:
                context = await playwright.chromium.launch_persistent_context(
                    profile.directory, headless=False, channel=os.getenv("L1_BROWSER_CHANNEL") or None,
                    accept_downloads=False,
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    await page.goto(DOUBAO_HOME, wait_until="domcontentloaded")
                    await page.bring_to_front()
                    await wait_for_manual_login(context)
                finally:
                    with suppress(BrowserError):
                        await context.close()
    except (OSError, GatewayError, BrowserError):
        raise SystemExit("Could not complete browser login. Check Chromium, the profile, and network access.") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-id")
    parser.add_argument("--profiles-file", type=Path)
    args = parser.parse_args()
    asyncio.run(login(args.profile_id, args.profiles_file))
