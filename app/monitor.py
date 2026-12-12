"""Single-instance monitor worker. Run with python -m app.monitor."""
import hashlib
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv

from .feishu import card, clean, report, send, task_text
from .monitor_store import Store, now

# Only tasks with a real, single chat. Never run the panel's bulk action.
CHAT_TASKS = {
    "Model_chat_GLM5.2", "WorkBuddy_Valorant", "expert_use_maidehao",
    "expert_use_douyinyin", "expert_use_shangjia_xuanchuan", "expert_use_bowangwang",
}
MANUAL_SIGNUPS = {
    "Library_read", "chat_5", "create_canvas", "automation_1", "template_5",
    "playbook_prompt", "expert_5", "Expert_team_use_3", "Hp_Appearance", "skill_1",
}
ERRORS = {
    "workbuddy_quota_exhausted": "客户端密钥额度耗尽",
    "workbuddy_auth_error": "密钥鉴权或模型权限异常",
    "workbuddy_rate_limited": "请求限流",
    "workbuddy_model_unavailable": "模型不可用",
    "workbuddy_timeout": "推理超时",
    "workbuddy_unavailable": "上游不可用",
    "workbuddy_network_error": "无法连接 WorkBuddy",
    "workbuddy_invalid_response": "模型响应异常",
}
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError)


def enabled(env, key):
    return env.get(key, "true").lower() in ("1", "true")


class Monitor:
    def __init__(self, store, client, env):
        self.store, self.client, self.env = store, client, env
        self.gateway = env.get("MONITOR_GATEWAY_URL", "http://127.0.0.1:8787").rstrip("/")
        self.panel = env["WORKBUDDY_BASE_URL"].rstrip("/").removesuffix("/v1") + "/panel/api"
        self.times = sorted(env.get("MONITOR_REPORT_TIMES", "08:00,14:00,20:00").split(","))
        if not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in self.times):
            raise ValueError("Invalid report times")
        self.interval = max(30, int(env.get("MONITOR_INTERVAL_SECONDS", 300)))
        self.critical = int(env.get("WORKBUDDY_CREDIT_CRITICAL", 100))
        self.warning = int(env.get("WORKBUDDY_CREDIT_WARNING", 500))
        self.hook = env.get("FEISHU_WEBHOOK_URL", "")
        if self.hook:
            parsed = urlsplit(self.hook)
            if parsed.scheme != "https" or parsed.hostname != "open.feishu.cn" or not parsed.path.startswith("/open-apis/bot/v2/hook/"):
                raise ValueError("Invalid Feishu webhook")
        self.next_check = 0

    def api(self, path, payload=None, gateway=False, timeout=15, params=None):
        token = self.env["GATEWAY_ADMIN_TOKEN" if gateway else "WORKBUDDY_PANEL_TOKEN"]
        response = self.client.request("GET" if payload is None else "POST",
                                       (self.gateway if gateway else self.panel) + path,
                                       headers={"Authorization": "Bearer " + token},
                                       json=payload, params=params, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("ok") is False:
            raise ValueError("Bad response")
        return data

    def deliver(self, payload):
        status = "未配置飞书"
        if self.hook:
            status = "发送失败"
            for delay in (0, 2, 5):
                time.sleep(delay)
                try:
                    send(self.client, self.hook, self.env.get("FEISHU_WEBHOOK_SECRET"), payload)
                    status = "已送达"
                    break
                except FAILURES:
                    continue
        self.store.put("delivery", {"time": now().isoformat(), "status": status})
        if status != "已送达":
            logging.warning("Monitor: %s", status)
        return status == "已送达"

    def alert(self, key, issue, stamp):
        previous = self.store.get("alarm:" + key)
        if not issue and not previous:
            return
        if previous and previous["issue"] == issue and stamp - previous["at"] < 21600:
            return
        if previous and stamp - previous["at"] < 60 and not previous["sent"] and issue:
            return
        if not issue and not previous["sent"]:
            self.store.put("alarm:" + key, None)
            return
        message = issue or previous["issue"] + " · 已恢复"
        sent = self.deliver(card("WorkBuddy · " + ("告警" if issue else "恢复"),
                                 [message, now().strftime("%m-%d %H:%M 北京时间")],
                                 "red" if issue else "green"))
        if issue:
            self.store.put("alarm:" + key, {"issue": issue, "at": stamp, "sent": sent})
        elif sent:
            self.store.put("alarm:" + key, None)

    def tasks(self, path, state, save, snapshot, allow_chat):
        def listing():
            rows = self.api(path + "/tasks")["tasks"]
            if not isinstance(rows, list) or not all(isinstance(t, dict) and t.get("task_code") for t in rows):
                raise ValueError("Bad task list")
            return [t for t in rows if not t.get("claimed") and not t.get("locked")
                    and t.get("accept_status") != "claimed"]

        rows = listing()
        changed = False
        failed = 0
        if enabled(self.env, "WORKBUDDY_TASKS_ENABLED"):
            signups = [t["task_code"] for t in rows if t["task_code"] in MANUAL_SIGNUPS
                       and not t.get("claimable") and t.get("accept_status") == "not_accepted"]
            if signups:
                try:
                    self.api(path + "/tasks/accept", {"task_codes": signups})
                    changed = True
                except FAILURES:
                    failed += len(signups)
            for t in rows:
                code = t["task_code"]
                if code in state["claimed"]:
                    continue
                if t.get("claimable"):
                    action = "claim"
                elif (allow_chat and code in CHAT_TASKS and code not in state["tried"] and t.get("credit", 0) > 0
                      and t.get("target", 0) > t.get("current", 0)
                      and enabled(self.env, "WORKBUDDY_CHAT_TASKS_ENABLED")):
                    action = "auto"
                    state["tried"].append(code)
                    save()  # A timeout must not trigger a second paid chat.
                else:
                    continue
                changed = True
                try:
                    result = self.api(path + "/tasks/" + action, {"task_code": code}, timeout=90)
                    if result.get("already_claimed") or result.get("skipped"):
                        continue
                    if result.get("ok") and (action == "claim" or result.get("claimed")):
                        credit = result.get("credit")
                        if isinstance(credit, int) and credit > 0:
                            state["claimed"][code] = f"{clean(t.get('title')) or clean(code)} +{credit} 积分"
                            save()
                    else:
                        failed += 1
                except FAILURES:
                    failed += 1
        if changed:
            rows = listing()
        snapshot["todo"] = [task_text(t) for t in rows if t["task_code"] not in state["claimed"]]
        snapshot["tasks"] = f"成长任务 · 待办 {len(snapshot['todo'])} 项"
        if failed:
            snapshot["tasks"] += f"\n{failed} 项自动操作未确认，请核对任务中心"

    def account(self, dt, s, full, manual):
        accounts = self.api("/overview")["accounts"]
        uid = self.env.get("WORKBUDDY_MONITOR_UID")
        if uid:
            accounts = [a for a in accounts if a["uid"] == uid]
        if len(accounts) != 1:
            s["issues"]["account"] = s["account"] = "请核对账号绑定及监控 UID"
            return
        a = accounts[0]
        uid = a["uid"]
        if not re.fullmatch(r"[\w.-]+", uid) or uid in (".", ".."):
            raise ValueError("Invalid UID")
        path = "/accounts/" + uid
        key = "account:" + hashlib.sha256(uid.encode()).hexdigest()
        day = dt.date().isoformat()
        state = self.store.get(key, {})
        if state.get("day") != day:
            state = {"day": day, "tries": 0, "tried": [], "claimed": {}, "last": state.get("last")}

        def save():
            self.store.put(key, state)

        if state["last"]:
            s["balance"] = "未知，上次 " + state["last"]
        if a.get("disabled") or a.get("proxy_blocked"):
            reason = a.get("disabled_reason", "")
            label = "账号已禁用，请核对授权" if a.get("disabled") else "代理不可用"
            if re.search(r"账号已封禁|account banned", reason, re.I):
                label = "账号已封禁"
            s["issues"]["account"] = s["account"] = label
            return
        personal = not a.get("enterprise") and a.get("realm", "cn") == "cn"
        due = dt.strftime("%H:%M") >= "07:30"
        if not personal:
            s["checkin"] = s["tasks"] = "该账号不适用"
        else:
            # A UTC panel can still be reporting yesterday's check-in before 08:00 CST.
            # The per-account check-in endpoint also confirms already-signed days.
            if a.get("checkin_done") and dt.hour >= 8:
                state["signed"] = True
            if (not state.get("signed") and enabled(self.env, "WORKBUDDY_CHECKIN_ENABLED")
                    and (manual or (due and state["tries"] < 2))):
                state["tries"] += 1
                save()
                try:
                    state["signed"] = bool(self.api(path + "/checkin", {}).get("checkin_done"))
                except FAILURES:
                    pass
            save()
            s["checkin"] = "已签到" if state.get("signed") else "未签到"
            if not state.get("signed") and state["tries"] >= 2:
                s["issues"]["checkin"] = "签到两次未确认"
            if full or (due and not state.get("scanned")):
                try:
                    self.tasks(path, state, save, s, not (a.get("cooling") or a.get("paused")))
                    state["scanned"] = True
                    save()
                except FAILURES:
                    s["tasks"] = "任务查询失败，请在成长计划中核对"
            s["claimed"] = list(state["claimed"].values())
        if full:
            try:
                params = {"uid": uid, "from": int(dt.replace(
                    hour=0, minute=0, second=0, microsecond=0).timestamp())}
                # Panel ledger writes can lag behind a successful claim receipt.
                confirmed = sum(int(match[1]) for text in state["claimed"].values()
                                if (match := re.search(r"\+(\d+) 积分$", text)))
                for delay in (0, 1, 2):
                    time.sleep(delay)
                    log = self.api("/credit_log", params=params)
                    logged_tasks = sum(int(row["credit"]) for row in log.get("by_source", [])
                                       if row["key"] == "task")
                    if logged_tasks >= confirmed:
                        s["income"] = f"{int(log['total'])} 积分"
                        break
                else:
                    # A receipt from another panel may never enter this panel's local ledger.
                    minimum = int(log["total"]) - logged_tasks + confirmed
                    s["income"] = f"至少 {minimum} 积分（含领奖回执）"
                for row in log.get("by_source", []):
                    if row["key"] == "checkin":
                        s["checkin"] += f"（+{int(row['credit'])} 积分）"
            except FAILURES:
                pass
        try:
            credits = self.api(path + "/balance", {})["credits"]
            if type(credits) is not int or credits < 0:
                raise ValueError("Invalid balance")
            s["balance"] = f"{credits} 积分"
            state["last"] = f"{credits} 积分（{dt:%m-%d %H:%M}）"
            save()
            s["account"] = "在线"
            if credits <= self.warning or credits <= self.critical:
                level = "耗尽" if not credits else "严重不足" if credits <= self.critical else "偏低"
                s["issues"]["balance"] = "账号积分" + level
        except FAILURES:
            s["issues"]["balance"] = "余额刷新失败，账号授权待核实"
        if a.get("paused") or a.get("cooling"):
            s["account"] = "暂停选号" if a.get("paused") else "冷却中"
            s["issues"]["account"] = s["account"]

    def events(self):
        with self.store.db() as db:
            rows = db.execute("SELECT id,outcome FROM events WHERE id>? AND channel='wb' ORDER BY id",
                              (self.store.get("cursor", 0),)).fetchall()
        streak = self.store.get("streak", 0)
        for i, outcome in rows:
            if outcome == "ok":
                streak = 0
                self.alert("traffic", None, time.time())
            elif outcome in ERRORS:
                streak += 1
                if streak >= int(self.env.get("MONITOR_FAILURE_THRESHOLD", 3)) or outcome in ("workbuddy_auth_error", "workbuddy_quota_exhausted",
                                              "workbuddy_network_error"):
                    self.alert("traffic", ERRORS[outcome] + "，请检查备用通道用量", time.time())
            else:
                streak = 0
        if rows:
            self.store.put("cursor", rows[-1][0])
            self.store.put("streak", streak)

    def inspect(self, dt, full, manual=False):
        day = dt.date().isoformat()
        s = dict(time=dt.strftime("%m-%d %H:%M"), issues={}, account="未知", balance="未知",
                 checkin="未知", income="未知", tasks="任务状态未知", todo=[], gateway="未知",
                 circuit="未知", probe="未执行", stats=self.store.stats(day))
        issues = s["issues"]
        try:
            lane = self.api("/status", gateway=True)["workbuddy"]
            s["gateway"] = "正常"
            s["circuit"] = {"closed": "正常", "open": "已熔断", "disabled": "通道关闭",
                            "half_open": "等待恢复"}.get(lane["state"], "未知")
            if lane["state"] != "closed":
                issues["circuit"] = "WorkBuddy " + s["circuit"]
        except FAILURES:
            issues["gateway"] = s["gateway"] = "网关状态接口不可用"
        try:
            self.account(dt, s, full, manual)
        except FAILURES:
            issues["panel"] = "面板不可用或管理凭据异常"
            previous = self.store.get("latest", {})
            if previous.get("balance", "").endswith("积分"):
                s["balance"] = f"未知，上次 {previous['balance']}（{previous['time']}）"
        if full and "gateway" not in issues:
            start = time.monotonic()
            try:
                self.api("/admin/workbuddy/probe", {}, gateway=True, timeout=130)
                s["probe"] = f"正常 · {time.monotonic()-start:.2f} 秒"
                s["circuit"] = "正常"
                issues.pop("circuit", None)
                self.alert("traffic", None, time.time())
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 409:
                    s["probe"] = "业务繁忙，已跳过"
                else:
                    try:
                        code = exc.response.json()["error"]["code"]
                    except FAILURES:
                        code = ""
                    issues["probe"] = s["probe"] = ERRORS.get(code, "模型探测失败")
            except FAILURES:
                issues["probe"] = s["probe"] = "模型探测无响应"
        for channel, label in (("wb", "WorkBuddy"), ("gateway", "网关")):
            n, total = s["stats"][channel]
            threshold = int(self.env.get("MONITOR_MIN_SUCCESS_PERCENT", 90))
            if total >= int(self.env.get("MONITOR_MIN_CALLS", 10)) and n * 100 < threshold * total:
                issues[channel + "_rate"] = f"{label} 今日成功率低于 {threshold}%"
        for key in ("gateway", "panel", "account", "balance", "checkin", "circuit", "probe", "wb_rate", "gateway_rate"):
            if key == "probe" and not (s["probe"].startswith("正常") or key in issues):
                continue
            if key in ("balance", "checkin", "account") and "panel" in issues:
                continue
            if key == "circuit" and "gateway" in issues:
                continue
            if key in ("balance", "checkin") and "account" in issues and s["checkin"] == "未知":
                continue
            if key in ("gateway", "panel") and key in issues:
                try:
                    retry = self.api("/status" if key == "gateway" else "/overview", gateway=key == "gateway")
                    if key == "gateway":
                        retry["workbuddy"]["state"]
                    elif not isinstance(retry["accounts"], list):
                        raise ValueError("Bad accounts")
                except FAILURES:
                    pass
                else:
                    continue
            self.alert(key, issues.get(key), dt.timestamp())
        self.store.put("health", s)
        if full:
            self.store.put("latest", s)
            for payload in report(s):
                self.deliver(payload)
                time.sleep(1.1)
        return s

    def tick(self, dt):
        day = dt.date().isoformat()
        stamp = dt.timestamp()
        with self.store.db() as db:
            jobs = {r[0] for r in db.execute("DELETE FROM jobs RETURNING name")}
            if self.store.get("pruned") != day:
                db.execute("DELETE FROM events WHERE day<?", ((dt.date()-timedelta(days=89)).isoformat(),))
                db.execute("INSERT OR REPLACE INTO state VALUES('pruned',json_quote(?))", (day,))
        if "test-notify" in jobs:
            self.deliver(card("ModelGateway · 测试", ["飞书通知已连通"]))
        slots = [day + t for t in self.times if t <= dt.strftime("%H:%M")]
        due = bool(slots and self.store.get("slot") != slots[-1])
        if not (due or jobs or stamp >= self.next_check):
            return
        self.inspect(dt, due or "check" in jobs, "checkin" in jobs)
        if due:
            self.store.put("slot", slots[-1])
        self.next_check = stamp + self.interval


def main():
    load_dotenv()
    env = os.environ
    if not env.get("WORKBUDDY_MONITOR_ENABLED", "").lower() in ("1", "true"):
        raise SystemExit("Enable WORKBUDDY_MONITOR_ENABLED first")
    if not all(env.get(k) for k in ("WORKBUDDY_PANEL_TOKEN", "GATEWAY_ADMIN_TOKEN", "FEISHU_WEBHOOK_URL")):
        raise SystemExit("Missing panel, gateway or webhook configuration")
    store = Store(env.get("MONITOR_DB", "data/monitor/state.db"))
    with httpx.Client(trust_env=False) as client, ThreadPoolExecutor(max_workers=1) as pool:
        monitor = Monitor(store, client, env)
        job = None
        while True:
            try:
                monitor.events()
                if job is None or job.done():
                    if job and job.exception():
                        logging.error("Monitor scan failed: %s", type(job.exception()).__name__)
                    store.put("heartbeat", now().isoformat())
                    job = pool.submit(monitor.tick, now())
            except Exception as exc:
                logging.error("Monitor worker error: %s", type(exc).__name__)
            time.sleep(3)


if __name__ == "__main__":
    main()
