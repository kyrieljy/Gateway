"""Isolated in-process mixed benchmark. No external traffic unless --live is explicit."""
import argparse
import asyncio
import base64
import gc
import io
import json
import logging
import math
import os
import secrets
import time
import tracemalloc
from collections import deque
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

from app.config import Settings
from app.main import create_app

CASES = ("text", "json", "audit", "product", "plan", "replica", "repair")
PATH = "/v1/chat/completions"


def image(label, color):
    pic = Image.new("RGB", (400, 280), color)
    draw = ImageDraw.Draw(pic)
    try:
        font = ImageFont.truetype("arial.ttf", 70)
    except OSError:
        font = ImageFont.load_default(size=70)
    draw.rounded_rectangle((40, 60, 360, 220), 16, fill="white")
    draw.text((200, 140), label, font=font, fill="black", anchor="mm")
    buf = io.BytesIO()
    pic.save(buf, format="PNG")
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," +
                                               base64.b64encode(buf.getvalue()).decode()}}


def sample(case, marker):
    prompts = {
        "text": "只原样输出任务编号，勿加其他内容。",
        "json": "将中文商品名称收纳盒写入name。",
        "audit": "审核商品图是否为普通安全商品，安全时safe填布尔值true。",
        "product": "识别两份商品包装，count填包装数量。",
        "replica": "分析参考图构图，将背景颜色写入background，只用中文红色或蓝色。",
        "plan": ('规划六张商品图，严格按此结构填写，shots中的元素必须为字符串，禁止嵌套对象：'
                 '{"id":"任务编号","labels":["图一数字","图二数字"],'
                 '"shots":["主图建议","俯拍建议","侧面建议","细节建议","使用建议","组合建议"]}。'
                 '将六个建议分别替换为不同的中文拍摄指令。'),
        "repair": r'按以下JSON格式返回，保留转义后的英文双引号：{"id":"任务编号","caption":"新品\"收纳盒\"上市"}。',
    }
    count = {"product": 2, "plan": 2, "replica": 1, "audit": 1}.get(case, 0)
    colors = ["red", "blue"] if int(marker[-1], 16) % 2 else ["blue", "red"]
    labels = [str(secrets.randbelow(9000) + 1000) for _ in range(count)]
    prompt = f"任务编号{marker}。{prompts[case]}"
    if case != "text":
        prompt += "只输出JSON对象，id为任务编号。"
    if count:
        prompt += "labels为按图片顺序读取的四位数字字符串数组。"
    parts = [{"type": "text", "text": prompt}]
    parts.extend(image(label, colors[i]) for i, label in enumerate(labels))
    payload = {"model": "doubao-workbuddy-only", "messages": [
        {"role": "user", "content": parts if count else prompt}]}
    if case != "text":
        payload["response_format"] = {"type": "json_object"}
    expected = {"id": marker}
    if labels:
        expected["labels"] = labels
    expected.update({"audit": {"safe": True}, "product": {"count": 2},
                     "replica": {"background": "红色" if colors[0] == "red" else "蓝色"},
                     "json": {"name": "收纳盒"}, "repair": {"caption": '新品"收纳盒"上市'}}.get(case, {}))
    return payload, expected


def mismatch(case, content, expected):
    if case == "text":
        return None if content.strip() == expected["id"] else "id"
    obj = json.loads(content)
    if not isinstance(obj, dict):
        return "object"
    for key, value in expected.items():
        if obj.get(key) != value or type(obj.get(key)) != type(value):
            return key
    if case == "plan":
        shots = obj.get("shots")
        if not (isinstance(shots, list) and len(shots) == 6 and
                all(isinstance(s, str) and s.strip() for s in shots) and len(set(shots)) == 6):
            return "shots"
    return None


def percentiles(samples):
    ordered = sorted(samples)
    return {f"p{p}": ordered[math.ceil(len(ordered)*p/100)-1] for p in (50, 90, 95)} if ordered else {}


async def stage(settings, level, count, *, live=False, seconds=0, virtual=False, offset=0, wave=False,
                on_start=None):
    samples = {}
    rows = []
    active = peak = 0
    waiting = deque(range(100)) if wave else None
    steps = [0] * 100 if wave else None
    ready = asyncio.Event()
    memory = []
    async def mock(request):
        marker = request.headers["X-Request-ID"]
        case, expected = samples[marker]
        data = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer " + settings.listingo_workbuddy_key
        assert marker in str(data["messages"][0]["content"])
        if router.metrics.running["listingo"] >= min(level, count):
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=5)
        await asyncio.sleep(.015)
        doc = dict(expected)
        if case == "plan":
            doc["shots"] = [f"产品视角{i}" for i in range(6)]
        content = marker if case == "text" else json.dumps(doc, ensure_ascii=False)
        if case == "repair":
            content = content.replace('\\"', '"')
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

    def forbidden(request):
        raise AssertionError("Unexpected route")
    if settings.l2_active or settings.l1_enabled or settings.trae_enabled or settings.monitor_db:
        raise ValueError("Benchmark requires isolated WorkBuddy only")
    app = create_app(settings, workbuddy_transport=None if live else httpx.MockTransport(mock),
                     transport=httpx.MockTransport(forbidden), trae_transport=httpx.MockTransport(forbidden))
    async with app.router.lifespan_context(app):
        router = app.state.router
        start = time.monotonic()
        virtual_now = 0
        if virtual:
            router.metrics.clock = lambda: 1800000000 + virtual_now
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://gateway") as client:
            async def one(i, queued, order):
                nonlocal active, peak
                marker = "trial-" + secrets.token_hex(8)
                case = (("audit", "product", "plan", "replica", "replica", "replica", "replica")[i % 7]
                        if wave else CASES[(offset + i) % len(CASES)])
                body, expected = sample(case, marker)
                samples[marker] = case, expected
                headers = {"Authorization": "Bearer " + settings.listingo_api_keys[0],
                           "X-Tenant-ID": f"test-{order}", "X-Request-ID": marker}
                if on_start:
                    on_start(marker)
                begin = time.monotonic()
                active += 1
                peak = max(active, peak)
                try:
                    resp = await client.post(PATH, headers=headers, json=body)
                finally:
                    active -= 1
                    samples.pop(marker, None)
                ms = round((time.monotonic()-begin)*1000)
                doc = resp.json()
                ok = resp.status_code == 200
                if resp.headers["X-Request-ID"] != marker or (ok and (
                        resp.headers["X-Gateway-Upstream"] != "l1_workbuddy" or
                        resp.headers["X-Gateway-Reused"] != "false" or
                        resp.headers["X-Gateway-Fallback-Reason"] != "none")):
                    raise RuntimeError("Unsafe route, reuse or request mismatch")
                reason = "http"
                if ok:
                    try:
                        reason = mismatch(case, doc["choices"][0]["message"]["content"], expected)
                    except (KeyError, IndexError, TypeError, ValueError):
                        reason = "schema"
                rows.append(dict(case=case, request_id=marker, status=resp.status_code,
                                 code=doc.get("error", {}).get("code"), valid=reason is None, mismatch=reason, ms=ms,
                                 wait_ms=round((begin-queued)*1000),
                                 repair=resp.headers.get("X-Gateway-JSON-Repair") == "json_repair"))
                if wave:
                    steps[order] += 1
                    if steps[order] < 7:
                        waiting.append(order)
                return ok

            issued = 0
            pending = set()
            stopped = False
            while pending or (not stopped and issued < count):
                while not stopped and issued < count and len(pending) < level and (not wave or waiting):
                    if seconds and time.monotonic()-start >= seconds:
                        stopped = True
                        break
                    order = waiting.popleft() if wave else issued % 100
                    index = order * 7 + steps[order] if wave else issued
                    pending.add(asyncio.create_task(one(index, start if wave else time.monotonic(), order)))
                    issued += 1
                if not pending:
                    break
                done, pending = await asyncio.wait(pending, return_when=asyncio.ALL_COMPLETED
                                                   if virtual else asyncio.FIRST_COMPLETED)
                if virtual:
                    virtual_now += 16
                    if virtual_now % 720 == 0:
                        memory.append(tracemalloc.get_traced_memory()[0])
                    ready.clear()
                for task in done:
                    if not task.result() and live:
                        stopped = True
            elapsed = time.monotonic() - start
            if wave:
                assert steps == [7] * 100
            if virtual:
                gc.collect()
                snapshot = tracemalloc.take_snapshot().filter_traces([
                    tracemalloc.Filter(True, str(Path(__file__).resolve().parents[1] / "app" / "*"))])
                app_bytes = sum(s.size for s in snapshot.statistics("filename"))
            capacity = router.capacity()["channels"]["listingo"]
            assert not capacity["in_flight"] and not router.workbuddy.running and not router.images.active
            assert not capacity["paid_fallbacks"] and not capacity["executing"]
            successes = sum(r["status"] == 200 for r in rows)
            n = len(rows)
            if not n:
                raise RuntimeError("No completed requests")
            return dict(level=level, live=live, count=n, successes=successes, memory_samples=memory,
                        app_bytes_end=app_bytes if virtual else None,
                        mean_executing=round(router.metrics.execution_seconds["listingo"] / elapsed, 3),
                        completed_orders=100 if wave else None,
                        valid=sum(r["valid"] for r in rows), elapsed_s=round(elapsed, 3),
                        technical_rate=round(successes/n, 5), business_rate=round(sum(r["valid"] for r in rows)/n, 5),
                        virtual_s=virtual_now, peak_clients=peak, peak_executing=capacity["peak_executing"],
                        latency_ms=percentiles([r["ms"] for r in rows]),
                        wait_ms=percentiles([r["wait_ms"] for r in rows]),
                        successes_per_hour=round(successes * 3600 / (virtual_now or elapsed), 2),
                        paid_fallbacks=capacity["paid_fallbacks"], repairs=sum(r["repair"] for r in rows),
                        remaining_slots_in_use=capacity["in_flight"], replay_entries=len(app.state.replays.entries),
                        stopped_on_failure=stopped and successes < n, rows=rows)


def read_usage(url, key, model):
    """Require a scoped key. Return only numeric counters from the local panel."""
    admin = os.environ["WORKBUDDY_PANEL_TOKEN"]
    if not admin or key in (admin, os.environ.get("WORKBUDDY_API_KEY")):
        raise ValueError("Independent Sidecar key required")
    with httpx.Client(base_url=url.rstrip("/").removesuffix("/v1") + "/panel/api/",
                      headers={"Authorization": "Bearer " + admin}, trust_env=False) as panel:
        entry = next((k for k in panel.get("keys").raise_for_status().json()["keys"]
                      if k.get("secret") == key), None)
        if (not entry or not entry.get("enabled") or entry.get("expired") or not entry.get("groups")
                or entry.get("models") != [model.removeprefix("cn:")] or entry.get("allowed_targets")
                or not any(entry[p + "_limit"].get(unit, 0) > 0
                           for p in ("total", "daily") for unit in ("credits", "requests"))):
            raise ValueError("Require enabled, group-scoped, model-locked, quota-limited WorkBuddy key")
        accounts = panel.get("overview").raise_for_status().json()["accounts"]
        eligible = [a for a in accounts if set(entry["groups"]).intersection(a.get("groups", []))
                    and a.get("realm", "cn") == "cn" and a.get("credits", 0) > 0
                    and not any(a.get(k) for k in ("disabled", "cooling", "paused", "proxy_blocked"))]
        if not eligible:
            raise RuntimeError("No eligible account with known balance")
        return entry["used"]["credits"]


def isolated(level, url="http://127.0.0.1:17863", key="mock-only", model="cn:glm-5.3-flash"):
    return Settings((secrets.token_hex(),), secrets.token_hex(), workbuddy_enabled=True,
                    workbuddy_key=secrets.token_hex(), workbuddy_url=url, workbuddy_model=model,
                    workbuddy_concurrency=level, workbuddy_supports_vision=True,
                    listingo_api_keys=(secrets.token_hex(),), listingo_workbuddy_key=key,
                    listingo_concurrency=level)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--levels", nargs="+", type=int, default=[2, 4, 6, 8, 12])
    parser.add_argument("--budget", type=int, default=0)
    parser.add_argument("--seconds", type=int, default=0)
    args = parser.parse_args()
    if args.seconds and (not args.live or len(args.levels) != 1 or args.seconds < 0):
        parser.error("Use --seconds only for a single live level")
    if not all(1 <= n <= 12 for n in args.levels):
        parser.error("levels must be in 1..12")
    if args.live:
        if (args.budget <= 0 or max(args.levels) > min(int(os.environ["WORKBUDDY_MAX_CONCURRENCY"]),
                                                      int(os.environ.get("LISTINGO_MAX_CONCURRENCY", "2")))):
            parser.error("Specify approved budget and permitted levels")
        key = os.environ["LISTINGO_WORKBUDDY_API_KEY"]
        url = os.environ["WORKBUDDY_BASE_URL"]
        model = os.environ["WORKBUDDY_MODEL"]
        if os.environ.get("WORKBUDDY_SUPPORTS_VISION", "").lower() not in ("true", "1"):
            parser.error("Verify vision support first")
        if not key or not url.startswith(("http://127.0.0.1:", "https://")):
            parser.error("Use a restricted key and isolated Sidecar")
    else:
        key, url, model = "mock-only", "http://127.0.0.1:17863", "cn:glm-5.3-flash"
    remaining = args.budget
    runs = [(n, max(28, n*4), False, False) for n in args.levels]
    if not args.live:
        runs.extend([(6, 700, False, True), (6, 1350, True, False)])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf8") as out:
        for n, count, virtual, wave in runs:
            if args.live:
                if not remaining:
                    break
                count = remaining if args.seconds else min(remaining, count)
                before = read_usage(url, key, model)
            if virtual:
                tracemalloc.start()
            report = await stage(isolated(n, url, key, model), n, count, live=args.live, seconds=args.seconds,
                                 virtual=virtual, wave=wave)
            if args.live:
                try:
                    report["credits"] = round(read_usage(url, key, model) - before, 6)
                except (ValueError, RuntimeError, httpx.HTTPError):
                    report["credits"] = None
                    report["stopped_on_failure"] = True
                report["duration_met"] = report["elapsed_s"] >= args.seconds
            if virtual:
                report["python_bytes_end"], report["python_bytes_peak"] = tracemalloc.get_traced_memory()
                tracemalloc.stop()
            print(json.dumps(report), file=out, flush=True)
            print({k: v for k, v in report.items() if k != "rows"}, flush=True)
            remaining -= report["count"]
            if (report["stopped_on_failure"] or report["valid"] != report["count"]
                    or not report.get("duration_met", True) or report["peak_executing"] < n):
                raise SystemExit(1)


if __name__ == "__main__":
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
