"""Benchmark the real local gateway using synthetic images and read-only contract rules."""

import argparse
import asyncio
import json
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from statistics import mean
from time import monotonic
from uuid import uuid4

import httpx

from app.config import Settings, load_profiles
from app.main import create_app
from app.upstreams.l1_doubao_web import DoubaoWeb
from app.upstreams.selectors import Selectors
from scripts.verify_listingo_contract import load_contract, mug_reference

HALT_CODES = {"l1_site_limited", "needs_login", "upstream_rate_limited"}
CASE_NAMES = ("Travel tumbler", "Office tumbler", "Commuter tumbler", "Outdoor tumbler")
VISION_COLORS = {
    "Travel tumbler": (("blue", "蓝"), ("#3675ac", "#24588c", "#265d91", "#81afd1")),
    "Office tumbler": (("red", "红"), ("#bd343d", "#852231", "#852231", "#e78083")),
    "Commuter tumbler": (("green", "绿"), ("#40944d", "#255c33", "#255c33", "#87bf8a")),
    "Outdoor tumbler": (("yellow", "黄"), ("#efc831", "#b99214", "#b99214", "#f9df77")),
}
request_marker = ContextVar("benchmark_marker", default="")


@asynccontextmanager
async def benchmark_app(settings, raw_records):
    if not settings.l1_web_authorized:
        raise ValueError("Set L1_WEB_AUTHORIZED=true after confirming permitted use")
    selectors = Selectors.load(settings.l1_selectors_file)

    def observe(stage, reply):
        raw_records.write(json.dumps({
            "marker": request_marker.get(), "stage": stage, "reply": reply,
        }, ensure_ascii=False) + "\n")
        raw_records.flush()

    browsers = {
        profile.id: DoubaoWeb(
            profile.directory, selectors, headless=settings.l1_headless,
            channel=settings.l1_browser_channel, observe_json=observe if raw_records is not None else None,
        ) for profile in settings.profiles
    }
    app = create_app(settings, l1=browsers)
    try:
        async with app.router.lifespan_context(app):
            yield app
    finally:
        await asyncio.gather(*(browser.close() for browser in browsers.values()))


def plan_payload(contract, source, case: str, marker: str) -> tuple[dict, dict]:
    variables = {
        "platform": "Amazon", "market": "美国", "language": "英语", "input_language": "中文",
        "product_info": f"演示商品：{case}。以附图为准，保持外观，禁止补编参数。",
        "product_facts": {"schema_version": "1.0", "product_name": case, "category": "杯具", "sku_count": 1},
        "brand_style": "干净产品摄影", "aspect_ratio": "1:1",
        "image_plan": "由核心提示词智能匹配，共 7 张", "model_preference": "生成速度优先",
    }
    system = contract.append_runtime_contract(contract.render_prompt_variables(source, variables), 7)
    system += f"\n验收标记：只在第一项 image_type 末尾原样附加 {marker}。"
    return ({
        "model": "doubao-web-only",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "text", "text": json.dumps({**variables, "count": 7}, ensure_ascii=False)},
                mug_reference(0),
            ]},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }, variables)


def short_payload(marker: str) -> dict:
    return {
        "model": "doubao-web-only",
        "messages": [{"role": "user", "content": f'Only reply with this JSON: {{"marker":"{marker}"}}'}],
        "response_format": {"type": "json_object"},
    }


def vision_case(contract, source, case, marker):
    name = f"{case} {marker}"
    color_terms, palette = VISION_COLORS[case]
    body = {
        "model": "doubao-web-only",
        "messages": [
            {"role": "system", "content": source},
            {"role": "user", "content": [
                {"type": "text", "text": json.dumps({
                    "product_name": name, "category": "Drinkware", "sku_count": 1,
                    "instruction": "将提供的商品名（含末尾验收标记）原样写入 product_name。根据附图识别颜色。",
                }, ensure_ascii=False)},
                *(mug_reference(view, palette) for view in range(3)),
            ]},
        ],
        "response_format": {"type": "json_object"},
    }

    def verify(content):
        facts = contract.parse_product_facts(content)
        return {
            "sku_ok": facts.sku_count == 1,
            "marker_ok": facts.product_name == name and content.count(marker) == 1,
            "image_color_ok": any(token in color.lower() for color in facts.colors for token in color_terms),
        }

    return body, verify


def text_payload(marker: str, case: str | None = None) -> dict:
    prompt = f"请只回复这一行原样标识：{marker}" if case is None else (
        f"请用普通文本为演示商品 {case} 写一份包含七段的商品展示说明，合计约 500 字。"
        f"第一行只写任务标识 {marker}，正文不要再出现该标识。"
    )
    return {"model": "doubao-web-only", "messages": [{"role": "user", "content": prompt}]}


def text_verifier(marker: str, case: str | None = None):
    def check(content: str) -> dict[str, bool]:
        first_line, _, rest = content.strip().partition("\n")
        return {
            "marker_ok": first_line.strip() == marker and content.count(marker) == 1,
            "body_present": bool(rest.strip()) if case is not None else not rest.strip(),
        }
    return check


async def send(client, key, body, marker, verifier, enqueued) -> dict:
    started = monotonic()
    result = {"marker": marker, "wait_seconds": round(started - enqueued, 3)}
    context = request_marker.set(marker)
    try:
        response = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)
        result.update(
            http_status=response.status_code, profile=response.headers.get("X-Gateway-Profile"),
            gateway_ms=int(response.headers.get("X-Gateway-Latency-Ms", "0")),
            request_id=response.headers.get("X-Request-ID"),
            reused=response.headers.get("X-Gateway-Reused") == "true",
        )
        data = response.json()
        if not response.is_success:
            return {**result, "ok": False, "error": data["error"]["code"], "reason": data["error"]["message"]}
        content = data["choices"][0]["message"]["content"]
        checks = verifier(content)
        return {
            **result, **checks,
            "output_chars": len(content),
            "ok": all(checks.values()) and not result["reused"] and response.headers.get("X-Gateway-Upstream") == "l1_web",
        }
    except (ValueError, httpx.HTTPError, KeyError, IndexError) as error:
        return {**result, "ok": False, "error": type(error).__name__}
    finally:
        request_marker.reset(context)


def short_verifier(marker):
    return lambda content: {"marker_ok": json.loads(content) == {"marker": marker}}


def plan_verifier(contract, variables, marker):
    def check(content):
        plan = contract.parse_meta_prompt_plan(content, 7)
        return {
            "seven_images": True,
            "semantic_ok": not contract.validate_meta_prompt_semantics(plan, variables),
            "marker_ok": marker in plan.images[0].image_type and content.count(marker) == 1,
        }
    return check


def report_line(records, row):
    records.write(json.dumps(row, ensure_ascii=False) + "\n")
    records.flush()
    print(json.dumps(row, ensure_ascii=False), flush=True)


async def run_round(client, key, records, build_case, slots, round_number):
    queue = asyncio.Queue()
    for sample in CASE_NAMES:
        marker = f"BG-{uuid4().hex[:8]}"
        body, verifier = build_case(sample, marker)
        queue.put_nowait((body, marker, verifier))
    rows = []
    halted = asyncio.Event()
    start = monotonic()

    async def worker():
        while not queue.empty() and not halted.is_set():
            body, marker, verifier = queue.get_nowait()
            row = await send(client, key, body, marker, verifier, start)
            rows.append(row)
            report_line(records, {"kind": "request", "slots": slots, "round": round_number, **row})
            if row.get("error") in HALT_CODES:
                halted.set()

    await asyncio.gather(*(worker() for _ in range(slots)))
    wall = monotonic() - start
    passed = sum(row["ok"] for row in rows)
    summary = {
        "kind": "round", "slots": slots, "round": round_number, "planned": len(CASE_NAMES),
        "attempted": len(rows), "passed": passed, "wall_seconds": round(wall, 2),
        "passed_per_minute": round(passed * 60 / wall, 2),
        "mean_harness_wait_seconds": round(mean(row["wait_seconds"] for row in rows), 2),
        "halted": halted.is_set(),
    }
    report_line(records, summary)
    return summary, rows


async def compare(settings, records, build_case, selected_slots, rounds, *, text_only, raw_records):
    baseline = settings.profiles[0]
    results = []
    for slots in selected_slots:
        configured = replace(settings, l1_profiles=(replace(baseline, slots=slots),))
        key = settings.api_keys[0]
        totals, rows = [], []
        async with benchmark_app(configured, raw_records) as app:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
                marker = f"WARM-{uuid4().hex[:8]}"
                warm_body = text_payload(marker) if text_only else short_payload(marker)
                warm_check = text_verifier(marker) if text_only else short_verifier(marker)
                warm = await send(client, key, warm_body, marker, warm_check, monotonic())
                report_line(records, {"kind": "warmup", "slots": slots, **warm})
                if not warm["ok"]:
                    return False
                for round_number in range(1, rounds + 1):
                    summary, completed = await run_round(client, key, records, build_case, slots, round_number)
                    totals.append(summary)
                    rows.extend(completed)
                    if summary["halted"]:
                        break
        passed = sum(row["ok"] for row in rows)
        duration = sum(summary["wall_seconds"] for summary in totals)
        result = {
            "kind": "summary", "slots": slots, "planned": rounds * len(CASE_NAMES), "attempted": len(rows),
            "passed": passed, "wall_seconds": round(duration, 2), "passed_per_minute": round(passed * 60 / duration, 2),
            "mean_harness_wait_seconds": round(mean(row["wait_seconds"] for row in rows), 2),
            "mean_gateway_seconds": round(mean(row.get("gateway_ms", 0) for row in rows) / 1000, 2),
            "wrong_markers": sum(row.get("marker_ok") is False for row in rows),
            "limits_or_verification": sum(row.get("error") in HALT_CODES for row in rows),
        }
        report_line(records, result)
        results.append(result)
        if result["limits_or_verification"]:
            break
    complete = len(results) == len(selected_slots) and all(row["attempted"] == row["planned"] for row in results)
    if len(results) == 2 and complete:
        single, dual = sorted(results, key=lambda row: row["slots"])
        recommend = (
            dual["passed_per_minute"] > single["passed_per_minute"]
            and dual["passed"] >= single["passed"]
            and not dual["wrong_markers"] and not dual["limits_or_verification"]
        )
        report_line(records, {"kind": "decision", "recommended_slots": 2 if recommend else 1})
    return complete


async def verify_dual(settings, records, *, text_only, slots):
    ids = [profile.id for profile in settings.profiles]
    if len(ids) != 2:
        raise ValueError("Dual verification requires exactly two independently authorized profiles")
    settings = replace(settings, l1_profiles=tuple(replace(profile, slots=slots) for profile in settings.profiles))
    admin = {"Authorization": f"Bearer {settings.admin_token}"}

    async def short(client):
        marker = f"DUAL-{uuid4().hex[:8]}"
        body = text_payload(marker) if text_only else short_payload(marker)
        check = text_verifier(marker) if text_only else short_verifier(marker)
        return await send(client, settings.api_keys[0], body, marker, check, monotonic())

    async with benchmark_app(settings, None) as app:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
            results = await asyncio.gather(*(short(client) for _ in range(slots * len(ids))))
            for row in results:
                report_line(records, {"kind": "dual_parallel", **row})
            if not all(row["ok"] for row in results) or any(
                sum(row["profile"] == profile_id for row in results) != slots for profile_id in ids
            ):
                raise ValueError("Both real profiles did not pass")
            pause = await client.post("/admin/circuit/pause", params={"profile_id": ids[0]}, headers=admin)
            pause.raise_for_status()
            isolated = await short(client)
            report_line(records, {"kind": "dual_while_paused", **isolated})
            if not isolated["ok"] or isolated["profile"] != ids[1]:
                raise ValueError("The healthy profile did not handle work independently")
            reset = await client.post("/admin/circuit/reset", params={"profile_id": ids[0]}, headers=admin)
            reset.raise_for_status()
            if any(row["state"] != "closed" for row in reset.json()["profiles"]):
                raise ValueError("The paused profile did not recover")
            report_line(records, {"kind": "dual_reset", "profile": ids[0], "ok": True})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listingo-root", type=Path, default=Path.home() / "Documents/listingo")
    parser.add_argument("--slots", type=int, nargs="+", choices=(1, 2), default=(1, 2))
    parser.add_argument("--rounds", type=int, default=2, choices=(1, 2))
    parser.add_argument("--workload", choices=("listingo", "text", "product-vision"), default="listingo")
    parser.add_argument("--dual-profiles", type=Path)
    parser.add_argument("--dual-slots", type=int, choices=(1, 2), default=1)
    parser.add_argument("--raw-json-output", type=Path, help="Local file for raw synthetic benchmark replies")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    settings = replace(Settings.from_env(), l1_enabled=True, l2_fallback_enabled=False)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        records = stack.enter_context(args.output.open("x", encoding="utf-8"))
        raw_records = None
        if args.raw_json_output:
            args.raw_json_output.parent.mkdir(parents=True, exist_ok=True)
            raw_records = stack.enter_context(args.raw_json_output.open("x", encoding="utf-8"))
        report_line(records, {"kind": "run", "started": datetime.now().astimezone().isoformat(), "workload": args.workload})
        try:
            text_only = args.workload == "text"
            if args.dual_profiles:
                asyncio.run(verify_dual(replace(settings, l1_profiles=load_profiles(args.dual_profiles)), records,
                                        text_only=text_only, slots=args.dual_slots))
            else:
                if text_only:
                    def build_case(case, marker):
                        return text_payload(marker, case), text_verifier(marker, case)
                elif args.workload == "product-vision":
                    contract = load_contract(args.listingo_root)
                    source = (args.listingo_root / "backend/app/prompts/product_vision_v1.md").read_text(encoding="utf-8-sig")

                    def build_case(case, marker):
                        return vision_case(contract, source, case, marker)
                else:
                    contract = load_contract(args.listingo_root)
                    source = (args.listingo_root / "backend/app/prompts/ecommerce_meta_prompt_v1.md").read_text(encoding="utf-8-sig")

                    def build_case(case, marker):
                        body, variables = plan_payload(contract, source, case, marker)
                        return body, plan_verifier(contract, variables, marker)

                if not asyncio.run(compare(settings, records, build_case, args.slots, args.rounds,
                                           text_only=text_only, raw_records=raw_records)):
                    raise SystemExit("Benchmark halted before the complete workload")
        except (ValueError, httpx.HTTPError) as error:
            raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
