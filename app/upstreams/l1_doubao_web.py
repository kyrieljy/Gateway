import asyncio
import json
import re
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from time import monotonic
from typing import Callable
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout
from playwright.async_api import Page

from ..errors import InvalidJSON, NeedsLogin, RateLimited, SiteLimited, UpstreamError
from ..media import PreparedImage
from ..sanitizer import clean_output, clean_with_repair
from ..schemas import ChatRequest, ImagePart
from .base import UpstreamReply
from .browser_session import BrowserSession, PersistentBrowserSession
from .selectors import Selectors

DOUBAO_HOME = "https://www.doubao.com/chat/"
DOUBAO_HOSTS = frozenset({"www.doubao.com", "doubao.com"})
JSON_RESPONSE_RULE = (
    "本次接口要求：最终回复只能是一个完整、可解析的 JSON 对象。"
    "输入中的纯文本输出示例只用于理解字段内容，不能覆盖 JSON 格式。禁止 Markdown 代码围栏和解释文字。"
    "字符串内部的引号用中文引号或按 JSON 规则转义。对象字段和数组元素之间必须有英文逗号。"
)
REPAIR_PLAN_JSON = (
    "上一条套图策划的 JSON 语法有误。只修复上一条回复的 JSON 格式，不重新策划、不增加或省略项目。"
    "检查字段和数组元素的英文逗号，并将字段值内的未转义英文引号换成中文引号。"
    "仅返回修复后的完整 JSON 对象。"
)
JSON_RENDER_GRACE = 2.0
PLAN_TEXT_FIELD = re.compile(
    r'[{,]\s*"(?:picture_requirement|copywriting_requirements)"\s*:\s*"(?:[^"\\]|\\.)*\Z'
)
CAPTION_TEXT = r"[A-Za-z0-9][A-Za-z0-9 &!'?.%+()/,\u2013\u2014-]{0,250}"
INLINE_CAPTION = re.compile(
    rf'"({CAPTION_TEXT})"'
    r'(?=\s*(?:[\u3000-\u303f\u3400-\u9fff\uff00-\uffef(]|\\[nrt]|"(?=[A-Za-z0-9]|\s*[,}])'
    rf'|,\s*"{CAPTION_TEXT}"(?!\s*:)))'
)


def repair_plan_captions(reply: str) -> str:
    """Escape the unambiguous inline English captions seen in seven-image replies."""
    repaired = reply
    for _ in range(128):
        try:
            clean_output(repaired, True)
            return repaired
        except InvalidJSON:
            pass
        try:
            json.loads(repaired)
        except json.JSONDecodeError as error:
            start = error.pos - 1
            if error.msg != "Expecting ',' delimiter" or start < 0:
                return reply
        except (ValueError, RecursionError):
            return reply
        else:
            return reply
        caption = INLINE_CAPTION.match(repaired, start)
        if not caption or not PLAN_TEXT_FIELD.search(repaired, 0, start):
            return reply
        # The parser consumed the opening caption quote as the end of a JSON string.
        # This pattern consumes only the plain caption, never JSON delimiters.
        escaped = '\\"' + caption[1] + '\\"'
        repaired = repaired[:start] + escaped + repaired[caption.end():]
    return reply


@contextmanager
def browser_step(step: str):
    try:
        yield
    except BrowserError as error:
        text = str(error).lower()
        reason = next((label for marker, label in (
            ("strict mode violation", "multiple_matching_controls"),
            ("element is not enabled", "control_disabled"),
            ("intercepts pointer events", "control_obstructed"),
            ("target page, context or browser has been closed", "browser_closed"),
            ("timeout", "timeout"),
        ) if marker in text), "interaction_error")
        raise UpstreamError(502, "l1_browser_error", f"Browser step {step} failed: {reason}") from None


def web_prompt(request: ChatRequest) -> str:
    blocks = [JSON_RESPONSE_RULE] if request.expects_json else []
    image_index = 0
    for message in request.messages:
        parts = [message.content] if isinstance(message.content, str) else []
        if isinstance(message.content, list):
            for part in message.content:
                if isinstance(part, ImagePart):
                    image_index += 1
                    parts.append(f"[Attached image {image_index}]")
                else:
                    parts.append(part.text)
        blocks.append(f"[{message.role.upper()}]\n" + "\n".join(parts))
    if request.expects_json:
        blocks.append(JSON_RESPONSE_RULE)
    if request.max_tokens is not None and request.max_tokens <= 32:
        blocks.append("Keep the reply brief.")
    return "\n\n".join(blocks)


class DoubaoWeb:
    def __init__(
        self, profile: Path, selectors: Selectors, *, headless: bool = True,
        channel: str | None = None, home: str = DOUBAO_HOME, session: BrowserSession | None = None,
        observe_json: Callable[[str, str], None] | None = None,
    ):
        self.profile = profile
        self.selectors = selectors
        self.headless = headless
        self.channel = channel
        self.home = home
        self.hosts = DOUBAO_HOSTS if home == DOUBAO_HOME else {urlsplit(home).hostname}
        self.session = session or PersistentBrowserSession(profile, headless=headless, channel=channel)
        self.observe_json = observe_json

    async def start(self):
        return await self.session.start()

    async def close(self) -> None:
        await self.session.close()

    @asynccontextmanager
    async def _page(self):
        try:
            with browser_step("open_tab"):
                context = await self.start()
                page = await context.new_page()
            page.set_default_timeout(4_000)
            try:
                with browser_step("navigate"):
                    await page.goto(self.home, wait_until="domcontentloaded", timeout=12_000)
                yield page
            finally:
                with suppress(BrowserError, asyncio.TimeoutError):
                    await asyncio.wait_for(page.close(), timeout=0.75)
        except BrowserError:
            raise UpstreamError(502, "l1_browser_error", "Browser or page interaction failed") from None
        except OSError:
            raise UpstreamError(503, "l1_profile_error", "Browser profile is unavailable") from None

    async def _check_page(self, page: Page) -> None:
        site = urlsplit(page.url)
        if site.hostname not in self.hosts or site.scheme != urlsplit(self.home).scheme:
            raise NeedsLogin("unexpected_navigation")
        selectors = self.selectors
        if selectors.site_limited and await page.locator(selectors.site_limited).filter(visible=True).count():
            raise SiteLimited()
        reason = await self._authentication_reason(page)
        if reason:
            raise NeedsLogin(reason)
        if await page.locator(selectors.rate_limited).first.is_visible():
            raise RateLimited()
        if await page.locator(selectors.content_filtered).first.is_visible():
            raise UpstreamError(422, "upstream_content_filtered", "Web upstream filtered the request")
        if selectors.send_failed and await page.locator(selectors.send_failed).first.is_visible():
            # A failed-send marker can render before the authentication overlay.
            verification = page.locator(selectors.verification_required).or_(page.locator(selectors.login_required))
            try:
                await verification.filter(visible=True).first.wait_for(state="visible", timeout=1_200)
            except BrowserTimeout:
                pass
            else:
                raise NeedsLogin(await self._authentication_reason(page) or "authentication_overlay")
            if selectors.site_limited and await page.locator(selectors.site_limited).filter(visible=True).count():
                raise SiteLimited()
            if await page.locator(selectors.rate_limited).filter(visible=True).count():
                raise RateLimited()
            raise UpstreamError(502, "l1_send_failed", "The website reported that sending failed")

    async def _authentication_reason(self, page: Page) -> str | None:
        for reason, selector in (
            ("verification_overlay", self.selectors.verification_required),
            ("login_control", self.selectors.login_required),
        ):
            if await page.locator(selector).filter(visible=True).count():
                return reason
        return None

    async def _wait_for(self, page: Page, ready, code: str) -> None:
        until = monotonic() + 5
        while monotonic() < until:
            await self._check_page(page)
            if await ready():
                return
            await asyncio.sleep(0.1)
        raise UpstreamError(502, code, "Expected web page control did not become ready")

    async def _fresh_chat(self, page: Page) -> None:
        composer = page.locator(self.selectors.composer)
        previous_replies = page.locator(self.selectors.assistant_message)

        async def empty_composer() -> bool:
            return await composer.is_visible() and await previous_replies.count() == 0

        await self._wait_for(page, composer.is_visible, "l1_composer_missing")
        if urlsplit(page.url).path.rstrip("/") == urlsplit(self.home).path.rstrip("/") and await empty_composer():
            return
        new_chat = page.locator(self.selectors.new_chat)
        await self._wait_for(page, new_chat.is_visible, "l1_new_chat_missing")
        with browser_step("new_chat"):
            await new_chat.click()
        await self._wait_for(page, empty_composer, "l1_chat_not_empty")

    async def probe(self) -> None:
        async with self._page() as page:
            await self._fresh_chat(page)

    async def complete(self, request: ChatRequest, images: tuple[PreparedImage, ...]) -> UpstreamReply:
        async with self._page() as page:
            await self._fresh_chat(page)
            selectors = self.selectors
            if images:
                files = [
                    {"name": f"image-{index}.jpg", "mimeType": "image/jpeg", "buffer": image.jpeg}
                    for index, image in enumerate(images, 1)
                ]
                with browser_step("upload"):
                    await page.locator(selectors.file_input).set_input_files(files)

                async def uploaded() -> bool:
                    previews = await page.locator(selectors.uploaded_image).all()
                    if len(previews) != len(files):
                        return False
                    for item in previews:
                        if not await item.is_visible():
                            return False
                    return True

                await self._wait_for(page, uploaded, "l1_upload_not_ready")
            prompt = web_prompt(request)
            with browser_step("fill_composer"):
                composer = page.locator(selectors.composer)
                if len(prompt) >= 8_000:
                    await composer.fill(prompt, timeout=25_000)
                    inserted = await composer.evaluate(
                        "editor => 'value' in editor ? editor.value : editor.innerText", timeout=5_000
                    )
                    if "".join(inserted.split()) != "".join(prompt.split()):
                        raise UpstreamError(502, "l1_incomplete_input", "The browser editor did not retain the complete prompt")
                else:
                    await composer.fill(prompt)
            await self._check_page(page)
            try:
                with browser_step("send"):
                    await page.locator(selectors.send).click()
                with browser_step("read_reply"):
                    reply = await self._read_reply(page, expects_json=request.expects_json)
                if request.expects_json and self.observe_json:
                    self.observe_json("initial", reply)
                repair_kind = None
                if request.expects_json:
                    is_plan = all(key in prompt for key in ("picture_requirement", "copywriting_requirements"))
                    try:
                        cleaned, repair_kind = clean_with_repair(
                            reply, True, repair_captions=repair_plan_captions if is_plan else None,
                        )
                        if repair_kind:
                            reply = cleaned
                            if self.observe_json:
                                self.observe_json(repair_kind, reply)
                    except InvalidJSON:
                        if is_plan and "{" in reply and "}" in reply:
                            reply = await self._repair_plan_json(page)
                            repair_kind = "web_rewrite"
                            if self.observe_json:
                                self.observe_json("repair", reply)
                return UpstreamReply(reply, repair_kind=repair_kind)
            except (asyncio.CancelledError, BrowserError, UpstreamError):
                if selectors.stop_generation:
                    with suppress(BrowserError):
                        control = page.locator(selectors.stop_generation).filter(visible=True).first
                        if await control.is_visible():
                            await control.click(timeout=650)
                raise

    async def _repair_plan_json(self, page: Page) -> str:
        with browser_step("repair_json"):
            replies = page.locator(self.selectors.assistant_message)
            previous_count = await replies.count()
            await page.locator(self.selectors.composer).fill(REPAIR_PLAN_JSON)
            await self._check_page(page)
            await page.locator(self.selectors.send).click()
            return await self._read_reply(page, expects_json=True, previous_count=previous_count)

    async def _read_reply(self, page: Page, *, expects_json: bool, previous_count: int = 0) -> str:
        selectors = self.selectors
        replies = page.locator(selectors.assistant_message)
        message = replies.last
        content = message.locator(selectors.assistant_content).filter(visible=True)
        previous = ""
        stable_since = monotonic()
        while True:
            await self._check_page(page)
            idle = await page.locator(selectors.generating).filter(visible=True).count() == 0
            complete = (
                idle and await replies.count() > previous_count
                and await message.locator(selectors.message_complete).first.is_visible()
            )
            current = ""
            if complete:
                current = "\n".join(await content.all_inner_texts()).strip()
                if expects_json:
                    code_blocks = content.locator("code").and_(page.locator("pre code"))
                    blocks = await code_blocks.filter(visible=True).all_text_contents()
                    if len(blocks) == 1 and blocks[0].lstrip().startswith("{"):
                        current = blocks[0].strip()
            now = monotonic()
            if current != previous:
                previous, stable_since = current, now
            if current and now - stable_since >= 0.75:
                if not expects_json or now - stable_since >= JSON_RENDER_GRACE:
                    return current
                try:
                    clean_output(current, True)
                except InvalidJSON:
                    # Let the rendered content settle before treating it as malformed.
                    pass
                else:
                    return current
            await asyncio.sleep(0.15)
