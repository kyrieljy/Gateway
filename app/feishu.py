"""Feishu interactive cards. Every text node uses plain_text."""
import base64
import hashlib
import hmac
import re
import time


def clean(value):
    text = re.sub(r"(?i)\b[\w+.-]+://\S+|<[^>]*>|[\w-]{32,}", "", str(value or ""))
    return " ".join(text.split())[:240]


def task_text(task):
    title = clean(task.get("title")) or clean(task["task_code"]) or "未命名任务"
    credit = task.get("credit")
    reward = f"奖励 {credit} 积分" if isinstance(credit, int) and credit > 0 else "积分未注明"
    if task.get("energy"):
        reward += f" · {task['energy']} 能量"
    if task.get("claimable"):
        action = "已达标，请到任务中心确认领奖"
    else:
        parts = [clean(task.get(k)) for k in ("task_desc", "description")]
        action = "。".join(dict.fromkeys(filter(None, parts))) or "打开 WorkBuddy 成长计划，查看任务详情"
        if task.get("accept_status") not in ("accepted", "completed"):
            action = "先在任务中心接取，再操作。 " + action
    progress = f" · {task.get('current', 0)}/{task['target']}" if task.get("target") else ""
    return f"{title}{progress}\n{action}\n{reward}"


def card(title, sections, color="blue"):
    def plain(content):
        return {"tag": "plain_text", "content": content}

    elements = []
    for section in sections:
        if elements:
            elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": plain(section)})
    return {"msg_type": "interactive", "card": {
        "header": {"template": color, "title": plain(title)}, "elements": elements,
    }}


def ratio(pair):
    n, total = pair
    return f"{n}/{total}（{n / total:.1%}）" if total else "0/0（暂无调用）"


def report(snapshot):
    s = snapshot
    stats = s["stats"]
    sections = [
        f"账号　{s['account']}\n签到　{s['checkin']}\n余额　{s['balance']}\n今日入账　{s['income']}",
        f"今日业务 · 北京时间\nWorkBuddy　{ratio(stats['wb'])}\n网关整体　{ratio(stats['gateway'])}"
        f"\n方舟兜底 {stats['fallback']} 次 · 胜算云兜底 {stats.get('shengsuanyun', 0)} 次"
        f"\n常规图片 {stats['images']} 次",
        f"网关　{s['gateway']}\n模型推理　{s['probe']}\n熔断　{s['circuit']}",
        s["tasks"],
    ]
    if s.get("ssy_summary"):
        sections.append(s["ssy_summary"])
    accounts = s.get("accounts", [])
    if len(accounts) > 1:
        # Send one summary per reporting slot. The management API keeps the full lists.
        details = []
        size = 0
        for item in accounts:
            lines = [
                f"{item['label']} · {item['account']} · {item['checkin']}",
                f"余额 {item['balance']} · 今日入账 {item['income']}",
                f"已领奖 {len(item['claimed'])} 项 · {item['tasks']}",
            ]
            if item["claimed"]:
                lines.append("领奖　" + "、".join(item["claimed"])[:120])
            if item["todo"]:
                lines.append("待办　" + "、".join(t.splitlines()[0] for t in item["todo"])[:120])
            detail = "\n".join(lines)
            size += len(detail.encode())
            if size > 9500:
                break
            details.append(detail)
        sections[1:1] = details
        if len(details) < len(accounts) or s["todo"]:
            sections.append("完整账号明细与待办见网关管理接口 /admin/monitor/status")
        yield card("WorkBuddy 巡检 · " + s["time"], sections, "orange" if s["issues"] else "blue")
        return
    if s.get("claimed"):
        sections.append("今日自动领奖\n" + "\n".join(s["claimed"]))
    todo = s["todo"]
    if todo:
        sections.append(f"需要你操作 · 共 {len(todo)} 项\n" + todo[0])
    yield card("WorkBuddy 巡检 · " + s["time"], sections, "orange" if s["issues"] else "blue")
    for i in range(1, len(todo), 5):
        yield card(f"待办 {i+1}–{min(i+5, len(todo))} / {len(todo)}", todo[i:i+5], "orange")


def send(client, url, secret, payload):
    body = dict(payload)
    if secret:
        stamp = str(int(time.time()))
        digest = hmac.new(f"{stamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
        body.update(timestamp=stamp, sign=base64.b64encode(digest).decode())
    response = client.post(url, json=body, timeout=10)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("code", data.get("StatusCode")) != 0:
        raise ValueError("Webhook rejected")
