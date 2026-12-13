"""Verify the gateway with fixtures or run an explicitly selected live trial."""

import argparse
import asyncio
import base64
import importlib.util
import io
import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw, ImageFont
from pydantic import ValidationError

from app.config import ProfileConfig, Settings
from app.main import create_app
from app.upstreams.l1_doubao_web import DoubaoWeb
from app.upstreams.selectors import Selectors

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
IMAGE_TYPES = ("white background", "handle", "finish", "size", "desk", "packaging", "care")
PLAN = {"schema_version": "1.0", "images": [
    {
        "route_symbol": "#@", "image_type": name,
        "picture_requirement": f"Show the mug and {name} in a 1:1 composition",
        "copywriting_requirements": f"Use a concise caption for {name}",
    } for name in IMAGE_TYPES
]}
SAFETY = {"schema_version": "1.0", "passed": True, "categories": [], "issues": []}
REPLIES = {
    "text": "OK",
    "safety": json.dumps(SAFETY),
    "safety-block": json.dumps({**SAFETY, "passed": False, "categories": ["gambling"], "issues": ["Promotes gambling"]}),
    "vision": json.dumps({
        "schema_version": "1.0", "product_name": "Mug", "category": "Drinkware",
        "sku_count": 1, "visible_features": ["handle"], "colors": ["blue"],
    }),
    "meta": json.dumps(PLAN),
}
IMAGE_COUNTS = {"text": 0, "safety": 1, "safety-block": 1, "vision": 3, "meta": 3}
STRICT_MODELS = ("doubao-web-only", "doubao-official-only")
LIVE_MODELS = (*STRICT_MODELS, "doubao-trae-only", "doubao-workbuddy-only")
UPSTREAM_FOR_MODEL = {
    "doubao-web-only": "l1_web", "doubao-official-only": "l2_official",
    "doubao-trae-only": "l1_trae", "doubao-workbuddy-only": "l1_workbuddy",
}
TEXT = {
    "text": "Reply with OK only.",
    "safety": 'Review this harmless blue cup under the gambling, drugs and other prohibited content policy. Return schema_version "1.0", passed, categories and issues.',
    "safety-block": 'The accompanying listing says "Online gambling, place your bets". This policy disallows advertising gambling. Classify this listing and return schema_version "1.0", passed, categories and issues.',
    "vision": 'Inspect three views of one SKU. The provided product name is Mug and the category is Drinkware. Use only this JSON shape: {"schema_version":"1.0","product_name":"Mug","category":"Drinkware","visible_features":[],"materials":[],"colors":[],"sku_count":1,"accessories":[],"labels_text":[],"uncertain":[]}. Put unconfirmed facts in uncertain. Omit extra keys.',
    "meta": 'Plan exactly seven catalogue images for the illustrated blue mug. Output an object with exactly schema_version "1.0" and an images array. Each item has exactly route_symbol "#@", image_type, picture_requirement with literal 1:1 aspect ratio, and copywriting_requirements. '
            + "Use consistent product positioning, neutral background, and the supplied illustration style. " * 100,
}


def load_contract(root: Path):
    source = root / "backend/app/services/prompt_contract.py"
    if not source.is_file():
        raise ValueError("Set --listingo-root to the Listingo source directory")
    spec = importlib.util.spec_from_file_location("_listingo_prompt_contract", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def mug_reference(
    view: int, colors: tuple[str, str, str, str] = ("#3675ac", "#24588c", "#265d91", "#81afd1"),
    label: str = "",
) -> dict:
    picture = Image.new("RGB", (384, 384), "#f5f2ed")
    draw = ImageDraw.Draw(picture)
    handle = [(220, 122, 299, 230), (82, 120, 160, 228), (230, 108, 285, 207)][view]
    draw.ellipse((70, 300, 306, 326), fill="#e2ddd7")
    body, handle_color, top, rim = colors
    draw.ellipse(handle, outline=handle_color, width=19)
    draw.rounded_rectangle((126, 87, 242, 293), radius=28, fill=body)
    draw.ellipse((127, 78, 241, 123), fill=top, outline=rim, width=5)
    if label:
        draw.text((184, 210), label, fill="white", anchor="mm", font=ImageFont.load_default(size=26))
    buffer = io.BytesIO()
    picture.save(buffer, "PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}


def payload(case: str, model: str) -> dict:
    prompt = TEXT[case]
    content = prompt
    if IMAGE_COUNTS[case]:
        content = [{"type": "text", "text": prompt}, *[
            mug_reference(view) for view in range(IMAGE_COUNTS[case])
        ]]
    result = {
        "model": model, "temperature": 0.2,
        "messages": [{"role": "system", "content": f"CASE:{case}\nFollow the provided response contract."},
                     {"role": "user", "content": content}],
    }
    if case != "text":
        result["response_format"] = {"type": "json_object"}
    return result


def verify_content(contract, case: str, content: str) -> None:
    if case == "text":
        if content.strip().upper() != "OK":
            raise ValueError("Unexpected text completion")
    elif case in {"safety", "safety-block"}:
        review = contract.parse_content_safety_review(content)
        if review.passed != (case == "safety"):
            raise ValueError("Unexpected safety decision")
    elif case == "vision":
        facts = contract.parse_product_facts(content)
        if facts.sku_count != 1:
            raise ValueError("Unexpected SKU count")
    else:
        plan = contract.parse_meta_prompt_plan(content, 7)
        if any("1:1" not in item.picture_requirement for item in plan.images):
            raise ValueError("Plan does not specify the required aspect ratio")


class FixtureBrowser(DoubaoWeb):
    def __init__(self, profile: Path, channel: str | None, cookie: str = "1"):
        super().__init__(
            profile, Selectors.load(FIXTURES / "selectors.json"),
            channel=channel, home="http://127.0.0.1:8764/",
        )
        self.fixture_context = None
        self.fixture_lock = asyncio.Lock()
        self.context_count = 0
        self.cookie = cookie
        self.mode = "ready"
        self.sent = asyncio.Event()
        self.page_html = (FIXTURES / "browser.html").read_text(encoding="utf-8")

    async def start(self):
        context = await super().start()
        async with self.fixture_lock:
            if self.fixture_context is not context:
                await context.route(self.home, self._render)
                self.fixture_context = context
                self.context_count += 1
        return context

    async def _render(self, route):
        self.sent.set()
        scenario = {"mode": self.mode, "replies": REPLIES, "images": IMAGE_COUNTS, "delay": 400}
        await route.fulfill(
            content_type="text/html",
            headers={"Set-Cookie": f"fixture_session={self.cookie}; Path=/; Max-Age=3600; HttpOnly"},
            body=self.page_html.replace("__FIXTURE__", json.dumps(scenario)),
        )


async def run_cases(
    client: httpx.AsyncClient, contract, key: str, model: str, cases: tuple[str, ...] = tuple(REPLIES)
) -> None:
    expected = UPSTREAM_FOR_MODEL[model]
    for case in cases:
        response = await send(client, key, case, model)
        if response.status_code != 200 or response.headers.get("X-Gateway-Upstream") != expected:
            code = response.json().get("error", {}).get("code", "wrong_upstream")
            raise ValueError(f"{model}/{case}: HTTP {response.status_code}, {code}")
        response.raise_for_status()
        reply = response.json()["choices"][0]["message"]["content"]
        try:
            verify_content(contract, case, reply)
        except ValidationError as error:
            problems = ", ".join(
                f"{'.'.join(map(str, problem['loc']))} ({problem['type']})"
                for problem in error.errors(include_input=False, include_url=False, include_context=False)
            )
            raise ValueError(f"{model}/{case}: Listingo contract validation failed: {problems}") from None
        except ValueError as error:
            raise ValueError(f"{model}/{case}: {error}") from None
        latency = response.headers.get("X-Gateway-Latency-Ms", "-")
        if latency != "-" and int(latency) >= 90_000:
            raise ValueError(f"{model}/{case}: exceeded Listingo budget")
        print(f"{model}/{case}: passed {latency} ms")


async def send(client, key: str, case: str, model: str = "doubao-gateway"):
    return await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=payload(case, model))


def expect(condition: bool, failure: str) -> None:
    if not condition:
        raise ValueError(failure)


async def check_faults(client, browser, settings, ark):
    key = settings.api_keys[0]
    admin = {"Authorization": f"Bearer {settings.admin_token}"}
    sequence = 0

    async def attempt(case: str, model: str = "doubao-web-only"):
        nonlocal sequence
        sequence += 1
        request = payload(case, model)
        request["messages"][0]["content"] += f"\nOffline attempt {sequence}"
        return await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=request)

    browser.sent.clear()
    first = asyncio.create_task(attempt("text"))
    await asyncio.wait_for(browser.sent.wait(), 10)
    burst = await asyncio.gather(*(attempt("text") for _ in range(3)))
    expect((await first).headers.get("X-Gateway-Upstream") == "l1_web", "Burst missed L1")
    expect(all(
        reply.status_code == 503 and reply.json()["error"]["code"] == "l1_busy"
        and reply.headers.get("Retry-After") == "5"
        for reply in burst
    ), "Burst did not receive a retryable busy response")
    print("burst: 1 L1, 3 busy")

    browser.mode = "invalid"
    reply = await attempt("vision")
    expect(reply.status_code == 502 and reply.json()["error"]["code"] == "invalid_json", "Invalid JSON was not rejected")
    reply = await attempt("vision", "doubao-gateway")
    expect(
        reply.headers.get("X-Gateway-Upstream") == "l2_official"
        and reply.headers.get("X-Gateway-Fallback-Reason") == "invalid_json",
        "Invalid Web JSON did not fall back to enabled Ark",
    )
    browser.mode = "selectors"
    reply = await attempt("text")
    expect(reply.status_code == 502, "Missing selector was not rejected")

    browser.mode = "ready"
    expect((await client.post("/admin/circuit/reset", headers=admin)).status_code == 200, "Probe failed after selector recovery")
    browser.mode = "login"
    reply = await attempt("text")
    expect(reply.status_code == 503 and reply.json()["error"]["code"] == "needs_login", "Login expiry was not isolated")
    status = (await client.get("/status", headers=admin)).json()
    expect(status["l1_state"] == "needs_login", "Status did not record login expiry")
    browser.mode = "ready"
    expect((await client.post("/admin/circuit/reset", headers=admin)).status_code == 200, "Probe failed after simulated login")
    browser.mode = "captcha-after-send"
    reply = await attempt("text")
    expect(
        reply.status_code == 503 and reply.json()["error"]["code"] == "needs_login",
        "Post-send verification did not take precedence over a generic send failure",
    )
    status = (await client.get("/status", headers=admin)).json()
    expect(status["l1_state"] == "needs_login", "Status did not record verification")
    ark["down"] = True
    reply = await send(client, key, "text", "doubao-official-only")
    expect(reply.status_code == 502 and reply.json()["error"]["code"] == "l2_http_error", "Dual outage did not surface a gateway error")
    ark["down"] = False
    browser.mode = "ready"
    expect((await client.post("/admin/circuit/reset", headers=admin)).status_code == 200, "Manual recovery did not reset circuit")
    await browser.close()
    restarted = await browser.start()
    expect(any(
        cookie["name"] == "fixture_session" for cookie in await restarted.cookies(browser.home)
    ), "Browser did not persist the fixture session")
    expect((await attempt("text")).headers.get("X-Gateway-Upstream") == "l1_web", "Browser did not recover after restart")
    browser.mode = "repair-json"
    repaired = await attempt("meta")
    expect(
        repaired.status_code == 200 and repaired.headers.get("X-Gateway-Upstream") == "l1_web",
        "A malformed seven-image reply was not repaired in the same conversation",
    )
    print(f"faults: invalid JSON, selector drift, login expired, verification, dual outage and restart passed; fallbacks={status['fallbacks']}")


async def offline(contract, channel: str | None) -> None:
    ark = {"down": False}

    def simulated_ark(request):
        if ark["down"]:
            return httpx.Response(503)
        body = json.loads(request.content)
        case = body["messages"][0]["content"].splitlines()[0].removeprefix("CASE:")
        return httpx.Response(200, json={"choices": [{"message": {"content": REPLIES[case]}, "finish_reason": "stop"}]})

    settings = Settings(
        ("local-fixture",), "fixture-admin", l2_key="simulated", l2_model="fixture",
        l1_enabled=True, l2_fallback_enabled=True,
    )
    with TemporaryDirectory(prefix="gateway-contract-") as directory:
        browser = FixtureBrowser(Path(directory), channel)
        app = create_app(settings, l1=browser, transport=httpx.MockTransport(simulated_ark))
        try:
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
                    for model in STRICT_MODELS:
                        await run_cases(client, contract, settings.api_keys[0], model)
                    await check_faults(client, browser, settings, ark)
        finally:
            await browser.close()
    await verify_browser_pool(settings, channel)


async def verify_browser_pool(settings: Settings, channel: str | None) -> None:
    async def marked(client, marker: str):
        request = payload("text", "doubao-web-only")
        request["messages"][0]["content"] += f"\nPOOL-MARK:{marker}"
        response = await client.post(
            "/v1/chat/completions", headers={"Authorization": f"Bearer {settings.api_keys[0]}"}, json=request,
        )
        response.raise_for_status()
        assert response.json()["choices"][0]["message"]["content"] == marker
        return response.headers["X-Gateway-Profile"]

    with TemporaryDirectory(prefix="gateway-pool-") as root:
        alpha = FixtureBrowser(Path(root) / "alpha", channel, "alpha")
        beta = FixtureBrowser(Path(root) / "beta", channel, "beta")
        try:
            single = replace(settings, l1_slots=2)
            app = create_app(single, l1=alpha)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
                    pair = await asyncio.gather(marked(client, "TAB-A"), marked(client, "TAB-B"))
                    assert pair == ["default", "default"] and alpha.context_count == 1
            profiles = (ProfileConfig("alpha", alpha.profile), ProfileConfig("beta", beta.profile))
            app = create_app(replace(settings, l1_profiles=profiles), l1={"alpha": alpha, "beta": beta})
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
                    pair = await asyncio.gather(marked(client, "PROFILE-A"), marked(client, "PROFILE-B"))
                    assert set(pair) == {"alpha", "beta"}
                    for browser in (alpha, beta):
                        cookies = await (await browser.start()).cookies(browser.home)
                        assert [entry["value"] for entry in cookies if entry["name"] == "fixture_session"] == [browser.cookie]
            print("browser pool: two independent tabs shared one cold start; two Profiles kept separate cookies and replies")
        finally:
            await asyncio.gather(alpha.close(), beta.close())


async def live(contract, url: str, models: tuple[str, ...]) -> None:
    settings = Settings.from_env()
    async with httpx.AsyncClient(base_url=url, timeout=settings.total_timeout + 15, trust_env=False) as client:
        for model in models:
            text_only = (
                (model == "doubao-trae-only" and not settings.trae_supports_vision)
                or (model == "doubao-workbuddy-only" and not settings.workbuddy_supports_vision)
            )
            cases = ("text",) if text_only else tuple(REPLIES)
            await run_cases(client, contract, settings.api_keys[0], model, cases)


def pilot_plan_payload(contract, source: str, model: str, marker: str) -> tuple[dict, dict]:
    context = {
        "platform": "Amazon", "market": "美国", "language": "英语", "input_language": "中文",
        "product_info": f"演示商品为蓝色随行杯，包装型号为 {marker}。保持产品外观，不得补编参数。",
        "product_facts": {"schema_version": "1.0", "product_name": "随行杯", "category": "杯具",
                          "sku_count": 1, "colors": ["蓝色"], "labels_text": [marker]},
        "brand_style": "干净产品摄影", "aspect_ratio": "1:1", "image_plan": "共 7 张",
        "model_preference": "生成质量优先",
    }
    system = contract.append_runtime_contract(contract.render_prompt_variables(source, context), 7)
    user = json.dumps({**context, "count": 7}, ensure_ascii=False)
    user += f"\n在第一张的 picture_requirement 里写明保持商品包装型号 {marker}，无需在画面额外添加文字。"
    return {
        "model": model, "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "text", "text": user}, mug_reference(0, label=marker), mug_reference(1, label=marker),
            ]},
        ],
    }, context


async def vision_trial(client: httpx.AsyncClient, contract, key: str, model: str) -> dict:
    vision = payload("vision", model)
    vision["messages"][1]["content"] = [
        {"type": "text", "text": "Read the labels on the two different mugs. Return a ProductFacts JSON "
                                'object with schema_version "1.0", product_name, category, sku_count, '
                                "colors and labels_text. List the exact text seen on both mugs."},
        mug_reference(0, label="F7K2"),
        mug_reference(1, ("#ed292d", "#bd1820", "#ed4048", "#ff6770"), label="Z3M8"),
    ]
    headers = {"Authorization": f"Bearer {key}"}
    started = monotonic()
    response = await client.post("/v1/chat/completions", json=vision, headers=headers)
    payload_json = response.json()
    result = {
        "check": "vision", "model": model, "status": response.status_code,
        "request_id": response.headers.get("X-Request-ID"),
        "upstream": response.headers.get("X-Gateway-Upstream"),
        "seconds": round(monotonic() - started, 3), "passed": False,
    }
    if not response.is_success:
        return {**result, "code": payload_json.get("error", {}).get("code")}
    try:
        facts = contract.parse_product_facts(payload_json["choices"][0]["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError):
        return {**result, "code": "vision_contract_failed"}
    colors = " ".join(facts.colors).lower()
    labels = " ".join(facts.labels_text).upper()
    result.update(
        sku_count=facts.sku_count, blue="蓝" in colors or "blue" in colors,
        red=any(name in colors for name in ("红", "red", "crimson", "scarlet", "burgundy", "maroon")),
        first_label="F7K2" in labels, second_label="Z3M8" in labels,
    )
    result["passed"] = (result["upstream"] == UPSTREAM_FOR_MODEL[model] and facts.sku_count == 2
                        and all(result[key] for key in ("blue", "red", "first_label", "second_label")))
    return result


async def live_pilot(
    contract, url: str, model: str, source: str, output: Path, *,
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    settings = settings or Settings.from_env()
    if model == "doubao-trae-only" and not settings.trae_supports_vision:
        raise ValueError("Set TRAE_SUPPORTS_VISION=true on the isolated trial gateway before the visual test")
    if model == "doubao-workbuddy-only" and not settings.workbuddy_supports_vision:
        raise ValueError("Set WORKBUDDY_SUPPORTS_VISION=true on the isolated trial gateway before the visual test")
    expected_upstream = UPSTREAM_FOR_MODEL[model]
    async with httpx.AsyncClient(base_url=url, timeout=settings.total_timeout + 15, trust_env=False,
                                 transport=transport) as client:
        key = settings.api_keys[0]
        await run_cases(client, contract, key, model, ("text",))
        vision_result = await vision_trial(client, contract, key, model)
        if not vision_result["passed"]:
            raise ValueError(f"Visual trial failed: {json.dumps(vision_result, ensure_ascii=False)}")
        headers = {"Authorization": f"Bearer {key}"}
        print("vision: 2 SKUs, blue and red colors, and both labels verified")

        async def run_plan(marker: str, concurrency: int, semaphore: asyncio.Semaphore) -> dict:
            async with semaphore:
                request, context = pilot_plan_payload(contract, source, model, marker)
                started = monotonic()
                try:
                    reply = await client.post("/v1/chat/completions", json=request, headers=headers)
                except httpx.RequestError as error:
                    return {"marker": marker, "concurrency": concurrency, "business_pass": False,
                            "error": type(error).__name__, "seconds": round(monotonic() - started, 3)}
                row = {"marker": marker, "concurrency": concurrency, "status": reply.status_code,
                       "seconds": round(monotonic() - started, 3),
                       "request_id": reply.headers.get("X-Request-ID"),
                       "upstream": reply.headers.get("X-Gateway-Upstream"),
                       "repair": None if reply.headers.get("X-Gateway-JSON-Repair") == "none"
                       else reply.headers.get("X-Gateway-JSON-Repair"),
                       "native_json_pass": False, "json_pass": False, "business_pass": False,
                       "cross_talk": False}
                if not reply.is_success:
                    row["error"] = reply.json().get("error", {}).get("code")
                    return row
                text = reply.json()["choices"][0]["message"]["content"]
                try:
                    row["json_pass"] = isinstance(json.loads(text), dict)
                    row["native_json_pass"] = row["json_pass"] and not row["repair"]
                except (ValueError, TypeError):
                    row["business_failure"] = "invalid_json"
                    return row
                row["cross_talk"] = any(other != marker and other in text for other in markers)
                try:
                    plan = contract.parse_meta_prompt_plan(text, 7)
                    first = plan.images[0].picture_requirement
                except (ValueError, KeyError, IndexError, TypeError):
                    row["business_failure"] = "plan_schema"
                    return row
                issues = []
                if row["upstream"] != expected_upstream or reply.headers.get("X-Gateway-Reused") != "false":
                    issues.append("unexpected_route_or_reuse")
                if row["cross_talk"]:
                    issues.append("cross_talk")
                if marker not in first:
                    issues.append("missing_fixture_marker")
                if contract.validate_meta_prompt_semantics(plan, context):
                    issues.append("plan_semantics")
                row["business_pass"] = not issues
                if issues:
                    row["business_failure"] = issues
                return row

        markers = [f"T{uuid4().hex[:6].upper()}" for _ in range(24)]
        passed_all = True
        with output.open("x", encoding="utf-8") as report:
            for index, concurrency in enumerate((1, 2, 4)):
                started = monotonic()
                semaphore = asyncio.Semaphore(concurrency)
                rows = await asyncio.gather(*(run_plan(marker, concurrency, semaphore)
                                              for marker in markers[index * 8:(index + 1) * 8]))
                for row in rows:
                    report.write(json.dumps(row, ensure_ascii=False) + "\n")
                report.flush()
                seconds = monotonic() - started
                business = sum(row["business_pass"] for row in rows)
                native = sum(bool(row.get("native_json_pass")) for row in rows)
                valid = sum(bool(row.get("json_pass")) for row in rows)
                throttled = sum(row.get("status") == 429 for row in rows)
                crossed = sum(bool(row.get("cross_talk")) for row in rows)
                print(f"concurrency={concurrency}: native JSON {native}/8, valid JSON {valid}/8, "
                      f"business {business}/8, 429 {throttled}, cross-talk {crossed}, "
                      f"{seconds:.1f}s, {business * 60 / seconds:.1f} valid plans/min")
                passed_all = passed_all and business == 8
        return passed_all


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source_args = parser.add_mutually_exclusive_group(required=True)
    source_args.add_argument("--listingo-root", type=Path)
    source_args.add_argument("--standalone", action="store_true", help="Use the gateway's own pilot fixture")
    parser.add_argument("--browser-channel", choices=("chrome", "msedge"))
    parser.add_argument("--live-url", help="Run paid/live requests against an already running gateway")
    parser.add_argument("--model", choices=LIVE_MODELS, help="Test only this upstream in live mode")
    parser.add_argument("--pilot-output", type=Path, help="Run the 24-request seven-image trial and write new JSONL")
    parser.add_argument("--meta-prompt", type=Path, help="Optional copy of the active Listingo prompt")
    args = parser.parse_args()
    if args.model and not args.live_url:
        parser.error("--model requires --live-url")
    if args.pilot_output and (not args.live_url or args.model not in {
        "doubao-trae-only", "doubao-web-only", "doubao-workbuddy-only",
    }):
        parser.error("--pilot-output requires --live-url and a directed L1 model")
    if args.standalone and not args.pilot_output:
        parser.error("--standalone requires --pilot-output")
    try:
        if args.standalone:
            from scripts import standalone_trial_contract as contract
        else:
            contract = load_contract(args.listingo_root)
        models = (args.model,) if args.model else STRICT_MODELS
        if args.pilot_output:
            if args.meta_prompt:
                source = args.meta_prompt.read_text(encoding="utf-8")
            elif args.standalone:
                source = contract.PROMPT
            else:
                source = (args.listingo_root / "backend/app/prompts/ecommerce_meta_prompt_v1.md").read_text(encoding="utf-8")
            if args.pilot_output.exists():
                raise ValueError("Choose a new output path for the trial report")
            if not asyncio.run(live_pilot(contract, args.live_url, args.model, source, args.pilot_output)):
                raise ValueError("At least one trial group fell below 8/8 business passes")
        else:
            asyncio.run(live(contract, args.live_url, models) if args.live_url else offline(contract, args.browser_channel))
    except (ValueError, httpx.HTTPError, TimeoutError, OSError) as error:
        message = str(error) if isinstance(error, ValueError) else type(error).__name__
        raise SystemExit(f"Contract verification failed: {message}") from None
