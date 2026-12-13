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
from .monitor_store import Store, now, quota_key
from .pool_health import publish_pool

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
    "unexpected_route": "检测到意外上游，立即停用并核查付费线路",
    "paid_route_blocked": "已拦截可能付费的路由请求",
    "workbuddy_circuit_open": "通道熔断",
    "workbuddy_disabled": "专用通道未配置",
    "workbuddy_no_available_account": "没有可用授权账号",
    "workbuddy_quota_exhausted": "客户端密钥额度耗尽或账号积分不足，请核对",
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

        def execute(task, action):
            code = task["task_code"]
            try:
                result = self.api(path + "/tasks/" + action, {"task_code": code}, timeout=90)
            except FAILURES:
                return False
            if result.get("skipped"):
                return True
            if not result.get("ok") or not (action == "claim" or result.get("claimed") or result.get("already_claimed")):
                return False
            accounted.add(code)
            credit = result.get("credit")
            if type(credit) is int and credit > 0 and not result.get("already_claimed"):
                state["claimed"][code] = f"{clean(task.get('title')) or clean(code)} +{credit} 积分"
            else:
                state.setdefault("settled", []).append(code)
            save()
            return True

        rows = listing()
        accounted = set(state["claimed"]) | set(state.get("settled", []))
        failed = set()
        if enabled(self.env, "WORKBUDDY_TASKS_ENABLED"):
            signups = [t["task_code"] for t in rows if t["task_code"] in MANUAL_SIGNUPS
                       and t["task_code"] not in accounted and t["task_code"] not in state.get("accepted", [])
                       and not t.get("claimable") and t.get("accept_status") == "not_accepted"]
            if signups:
                try:
                    self.api(path + "/tasks/accept", {"task_codes": signups})
                    state.setdefault("accepted", []).extend(signups)
                    save()
                    rows = listing()  # Acceptance can make a reward immediately claimable.
                except FAILURES:
                    failed.update(signups)
            attempted = set()
            for t in rows:
                code = t["task_code"]
                if code in accounted or code in attempted:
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
                attempted.add(code)
                if not execute(t, action):
                    failed.add(code)
            if attempted:
                rows = listing()
                # One conversation can also unlock a separate reward. Never repeat the conversation.
                for t in rows:
                    code = t["task_code"]
                    if t.get("claimable") and code not in accounted and code not in attempted:
                        attempted.add(code)
                        if not execute(t, "claim"):
                            failed.add(code)
        snapshot["todo"] = [task_text(t) for t in rows if t["task_code"] not in accounted]
        snapshot["tasks"] = f"成长任务 · 待办 {len(snapshot['todo'])} 项"
        if failed:
            snapshot["tasks"] += f"\n{len(failed)} 项自动操作未确认，请核对任务中心"
            snapshot["issues"]["tasks"] = f"{len(failed)} 项成长任务操作未确认"

    def account(self, dt, s, full, manual, a, key):
        uid = a["uid"]
        path = "/accounts/" + uid
        day = dt.date().isoformat()
        state = self.store.get(key, {})
        if state.get("day") != day:
            state = {"day": day, "tries": 0, "tried": [], "claimed": {}, "last": state.get("last"),
                     "new_binding": not state}

        def save():
            self.store.put(key, state)

        if state["last"]:
            s["balance"] = "未知，上次 " + state["last"]
        personal = not a.get("enterprise") and a.get("realm", "cn") == "cn"
        if not personal:
            s["checkin"] = s["tasks"] = "该账号不适用"
        if a.get("disabled") or a.get("proxy_blocked"):
            reason = a.get("disabled_reason", "")
            label = "账号已禁用，请核对授权" if a.get("disabled") else "代理不可用"
            if re.search(r"账号已封禁|account banned", reason, re.I):
                label = "账号已封禁"
            s["issues"]["account"] = s["account"] = label
            return
        due = state.get("new_binding") or dt.strftime("%H:%M") >= "07:30"
        if personal:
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
                    state["scanned"] = "tasks" not in s["issues"]
                    save()
                except FAILURES:
                    state["scanned"] = False
                    save()
                    s["issues"]["tasks"] = s["tasks"] = "任务查询失败，请在成长计划中核对"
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
                    log = self.api("/credit_log", params={**params, "limit": 1})
                    logged_tasks = sum(int(row["credit"]) for row in log.get("by_source", [])
                                       if row["key"] == "task")
                    if logged_tasks >= confirmed:
                        s["income_credits"] = int(log["total"])
                        s["income"] = f"{int(log['total'])} 积分"
                        break
                else:
                    # A receipt from another panel may never enter this panel's local ledger.
                    minimum = int(log["total"]) - logged_tasks + confirmed
                    s["income_credits"] = minimum
                    s["income_minimum"] = True
                    s["income"] = f"至少 {minimum} 积分（含领奖回执）"
                for row in log.get("by_source", []):
                    if row["key"] == "checkin":
                        s["checkin"] += f"（+{int(row['credit'])} 积分）"
            except FAILURES:
                s["issues"]["income"] = "积分流水读取失败"
        try:
            credits = self.api(path + "/balance", {})["credits"]
            if type(credits) is not int or credits < 0:
                raise ValueError("Invalid balance")
            s["balance"] = f"{credits} 积分"
            s["balance_credits"] = credits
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

    def inspect_accounts(self, dt, s, full, manual):
        rows = self.api("/overview")["accounts"]
        if not isinstance(rows, list):
            raise ValueError("Invalid account list")
        selected = self.env.get("WORKBUDDY_MONITOR_UID", "").strip()
        numbers = self.store.get("account_numbers", {})
        seen = set()
        for account in rows:
            uid = account.get("uid") if isinstance(account, dict) else None
            if not isinstance(uid, str) or not re.fullmatch(r"[\w.-]+", uid) or uid in (".", ".."):
                s["issues"]["discovery"] = "已跳过无效账号记录，请检查面板"
                continue
            if uid in seen or selected not in ("", "*", uid):
                continue
            seen.add(uid)
            key = "account:" + hashlib.sha256(uid.encode()).hexdigest()
            if key not in numbers:
                numbers[key] = len(numbers) + 1
                self.store.put("account_numbers", numbers)
            label = f"账号 {numbers[key]:02d}"
            item = dict(label=label, issues={}, account="未知", balance="未知", checkin="未知",
                        income="未知", tasks="任务状态未知", claimed=[], todo=[])
            try:
                self.account(dt, item, full, manual, account, key)
            except FAILURES:
                item["issues"]["account"] = item["account"] = "账号巡检异常"
            s["accounts"].append(item)
            for field in ("account", "balance", "checkin", "tasks", "income"):
                issue = item["issues"].get(field)
                # No observation (disabled, skipped, or a light scan) cannot prove recovery.
                if not issue and (item[field] in ("未知", "任务状态未知") or
                                  (field == "balance" and "balance_credits" not in item)):
                    continue
                message = f"{label} · {issue}" if issue else None
                if issue:
                    s["issues"][label + "/" + field] = message
                self.alert(key + ":" + field, message, dt.timestamp())

        accounts = s["accounts"]
        accounts.sort(key=lambda a: a["label"])
        if not accounts:
            s["issues"]["discovery"] = s["account"] = "无可巡检账号，请检查绑定及监控范围"
            return
        online = sum(a["account"] == "在线" for a in accounts)
        personal = [a for a in accounts if a["checkin"] != "该账号不适用"]
        signed = sum(a["checkin"].startswith("已签到") for a in personal)
        s["summary"] = dict(count=len(accounts), online=online, signed=signed,
                            checkin_accounts=len(personal))
        if len(accounts) == 1:
            for field in ("account", "checkin", "tasks", "balance", "income", "claimed", "todo"):
                s[field] = accounts[0][field]
        else:
            s["account"] = f"{online}/{len(accounts)} 在线"
            s["checkin"] = f"{signed}/{len(personal)} 已签到" if personal else "不适用"
            for field in ("claimed", "todo"):
                s[field] = [a["label"] + " · " + text for a in accounts for text in a[field]]
            s["tasks"] = f"已领奖 {len(s['claimed'])} 项 · 待办 {len(s['todo'])} 项"
        for field in ("balance", "income"):
            metric = field + "_credits"
            values = [a[metric] for a in accounts if metric in a]
            s["summary"][metric] = sum(values) if values else None
            s["summary"][field + "_known"] = len(values)
            if len(accounts) > 1 and values:
                prefix = "至少 " if field == "income" and any(a.get("income_minimum") for a in accounts) else ""
                suffix = f"（已核实 {len(values)}/{len(accounts)}）" if len(values) < len(accounts) else ""
                s[field] = f"{prefix}{sum(values)} 积分{suffix}"

    def listingo_quota(self, dt):
        secret = self.env.get("LISTINGO_WORKBUDDY_API_KEY", "").strip()
        if not secret:
            return
        name = quota_key(secret)
        try:
            key = next((k for k in self.api("/keys")["keys"] if k.get("secret") == secret), None)
            if not key:
                self.alert("listingo_key", "Listingo 专用密钥不存在", dt.timestamp())
                raise ValueError("Missing key")
            groups = set(key.get("groups", []))
            accounts = [a for a in self.api("/overview")["accounts"]
                        if groups.intersection(a.get("groups", [])) and a.get("realm", "cn") == "cn"
                        and not any(a.get(k) for k in ("disabled", "proxy_blocked", "paused", "cooling"))]
            credits = [a.get("credits") for a in accounts]
            snapshot = dict(known=True, updated_at=dt.timestamp(), eligible_accounts=len(accounts),
                            balance=sum(credits) if credits and all(type(v) is int and v >= 0 for v in credits) else None)
            exhausted = False
            for period, used in (("daily", "today"), ("total", "used")):
                values = snapshot[period] = {}
                for unit in ("requests", "tokens", "credits"):
                    limit = key[period + "_limit"].get(unit, 0)
                    consumed = key[used][unit]
                    if any(type(v) not in (float, int) or v < 0 for v in (limit, consumed)):
                        raise ValueError("Invalid quota data")
                    remaining = max(0, limit - consumed) if limit else None
                    exhausted |= remaining == 0
                    values[unit] = dict(limit=limit or None, used=consumed, remaining=remaining)
            issue = None
            if key.get("expired") or not key.get("enabled"):
                issue = "专用密钥失效"
            elif not accounts:
                issue = "无可用授权账号"
            elif exhausted or snapshot["balance"] == 0:
                issue = "额度耗尽"
            snapshot["blocked"] = issue is not None
            self.store.put(name, snapshot)
            self.alert("listingo_key", "Listingo " + issue if issue else None, dt.timestamp())
        except FAILURES:
            self.store.put(name, {"known": False, "updated_at": self.store.get(name, {}).get("updated_at")})

    def events(self):
        with self.store.db() as db:
            rows = db.execute("SELECT id,outcome,channel FROM events WHERE id>? AND channel IN ('wb','listingo') "
                              "AND COALESCE(route,'') != 'dedicated' ORDER BY id",
                              (self.store.get("cursor", 0),)).fetchall()
        streak = self.store.get("streak", 0)
        limited = self.store.get("listingo_limited", 0)
        for i, outcome, channel in rows:
            if channel == "listingo":
                if outcome.startswith("shengsuanyun_"):
                    stamp = time.time()
                    if outcome == "shengsuanyun_started":
                        self.alert("listingo_ssy", "Listingo 普通任务已切换胜算云", stamp)
                    elif outcome == "shengsuanyun_budget_warning":
                        self.alert("listingo_ssy_budget", "Listingo 胜算云预算使用及预占达到 80%", stamp)
                    elif outcome == "shengsuanyun_budget_exhausted":
                        self.alert("listingo_ssy_budget", "Listingo 胜算云预算不足", stamp)
                    elif outcome == "shengsuanyun_unsettled":
                        self.alert("listingo_ssy_billing", "Listingo 胜算云账单待核对", stamp)
                    elif outcome in ("shengsuanyun_failed", "shengsuanyun_disabled"):
                        self.alert("listingo_ssy_health", "Listingo 胜算云不可用，请检查配置及账单", stamp)
                    elif outcome == "shengsuanyun_ok":
                        self.alert("listingo_ssy_health", None, stamp)
                    elif outcome == "shengsuanyun_budget_ok":
                        self.alert("listingo_ssy_budget", None, stamp)
                    continue
                if outcome.startswith("ark_"):
                    if outcome == "ark_started":
                        self.alert("listingo_ark", "Listingo 普通任务已切换方舟", time.time())
                    elif outcome in ("ark_budget_warning", "ark_budget_exhausted"):
                        self.alert("listingo_budget", "Listingo 方舟预算不足" if outcome == "ark_budget_exhausted"
                                   else "Listingo 方舟预算使用及预占达到 80%", time.time())
                    elif outcome in ("ark_disabled", "ark_unavailable", "ark_unsettled"):
                        self.alert("listingo_billing", "Listingo 方舟不可用或存在待核对账单", time.time())
                    elif outcome in ("ark_auth_error", "ark_connect_timeout", "ark_circuit_open"):
                        self.alert("listingo_ark_health", "Listingo 方舟鉴权失败" if outcome == "ark_auth_error"
                                   else "Listingo 方舟建连超时或熔断", time.time())
                    elif outcome == "ark_ok":
                        self.alert("listingo_ark_health", None, time.time())
                        self.alert("listingo_ssy", None, time.time())
                    continue
                limited = limited + 1 if outcome == "workbuddy_rate_limited" else 0
                if outcome in ("unexpected_route", "paid_route_blocked"):
                    self.alert(outcome, "Listingo " + ERRORS[outcome], time.time())
                elif outcome == "ok":
                    self.alert("listingo", None, time.time())
                    self.alert("listingo_ark", None, time.time())
                    self.alert("listingo_ssy", None, time.time())
                elif outcome in ERRORS and (outcome != "workbuddy_rate_limited" or
                                            limited >= int(self.env.get("MONITOR_FAILURE_THRESHOLD", 3))):
                    self.alert("listingo", "Listingo " + ERRORS[outcome], time.time())
                continue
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
            self.store.put("listingo_limited", limited)

    def inspect(self, dt, full, manual=False):
        day = dt.date().isoformat()
        s = dict(time=dt.strftime("%m-%d %H:%M"), issues={}, accounts=[], account="未知", balance="未知",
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
            self.inspect_accounts(dt, s, full, manual)
        except FAILURES:
            issues["panel"] = "面板不可用或管理凭据异常"
            previous = self.store.get("latest", {})
            if previous.get("balance", "").endswith("积分"):
                s["balance"] = f"未知，上次 {previous['balance']}（{previous['time']}）"
        self.listingo_quota(dt)
        if full and self.env.get("LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED", "").lower() in {"1", "true"}:
            try:
                info = self.api("/admin/capacity", gateway=True)["channels"]["listingo_shengsuanyun"]
                budget = info["budget"]
                state = {"disabled": "未启用", "unknown": "暂无调用", "healthy": "正常",
                         "degraded": "最近调用失败"}.get(info["health"], "未知")
                s["ssy_summary"] = f"胜算云　{state} · 近一小时执行 {info['last_hour']['executions']} 次"
                if budget["known"]:
                    s["ssy_summary"] += (f"\n今日估算 ¥{budget['spent_cny']:.4f} · 预占 ¥{budget['reserved_cny']:.4f}"
                                         f" · 剩余 ¥{budget['remaining_cny']:.4f}")
            except FAILURES:
                s["ssy_summary"] = "胜算云　统计暂不可用"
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
        for key in ("gateway", "panel", "discovery", "circuit", "probe", "wb_rate", "gateway_rate"):
            if key == "probe" and not (s["probe"].startswith("正常") or key in issues):
                continue
            if key == "discovery" and "panel" in issues:
                continue
            if key == "circuit" and "gateway" in issues:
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
    with httpx.Client(trust_env=False) as client, ThreadPoolExecutor(max_workers=2) as pool:
        monitor = Monitor(store, client, env)
        job = None
        snapshot = None
        while True:
            try:
                if any(env.get(name, "").lower() in {"1", "true"} for name in
                       ("LISTINGO_ARK_FAILOVER_ENABLED", "LISTINGO_SHENGSUANYUN_FAILOVER_ENABLED")):
                    if snapshot is None or snapshot.done():
                        if snapshot and snapshot.exception():
                            logging.warning("Pool evidence unavailable: %s", type(snapshot.exception()).__name__)
                        snapshot = pool.submit(publish_pool, monitor)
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
