"""The monitor holds the panel token. Publish only scoped, per-model evidence to the gateway."""
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path

FRESH_SECONDS = 10


def pool_key(secret):
    return "listingo_pool:" + hashlib.sha256(secret.encode()).hexdigest()


def read_pool(path, secret, model):
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("SELECT v FROM state WHERE k=?", (pool_key(secret),)).fetchone()
        data = json.loads(row[0]) if row else {}
        if 0 <= time.time() - data.get("at", 0) <= FRESH_SECONDS:
            state = data.get("models", {}).get(model)
            if state and state.get("state") in {"ready", "empty", "auth", "limited", "unavailable", "unknown"}:
                return dict(state, at=data["at"])
    except (sqlite3.Error, OSError, ValueError, AttributeError, TypeError):
        pass
    return {}


def timestamp(value):
    if not value:
        return 0
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return date.timestamp() if date.tzinfo and date.year > 1970 else 0


def account_state(account, model, stamp):
    if account.get("disabled"):
        return "auth", 0
    if account.get("paused") or account.get("proxy_blocked"):
        return "unknown", 0
    if account.get("cooling") and account.get("cool_kind") == "hard_credit":
        return "empty", 0
    if account.get("credits") == 0 and account.get("credits_total", 0) > 0:
        return "empty", 0
    if any(fnmatchcase(model.lower(), row["model"].lower()) for row in account.get("blocked_models") or []):
        return "unknown", 0
    for limit in account.get("rate_limited_models") or []:
        if limit["model"].removeprefix("cn:") == model:
            if limit["kind"] != "rate_limit":
                return "unknown", 0
            end = max(timestamp(limit.get("reset_at")), timestamp(limit.get("until")))
            if end > stamp:
                return "limited", end
    if account.get("cooling"):
        if account.get("cool_kind") == "soft_rate":
            end = timestamp(account.get("until")) or stamp + account.get("cool_remaining_sec", 0)
            if end > stamp:
                return "limited", end
        return "unknown", 0
    return "ready", 0


def valid_key(key):
    if not key or not key.get("enabled") or key.get("expired") or not key.get("groups") or key.get("allowed_targets"):
        return False
    for period, used in (("daily_limit", "today"), ("total_limit", "used")):
        for unit in ("credits", "requests", "tokens"):
            limit = key[period].get(unit, 0)
            if limit and key[used][unit] >= limit:
                return False
    return True


def classify(accounts, model, stamp, previous):
    states = [account_state(account, model, stamp) for account in accounts]
    kinds = {kind for kind, _ in states}
    if not states or kinds == {"auth", "empty"}:
        return {"state": "unavailable"}
    if kinds == {"auth"}:
        return {"state": "auth"}
    if kinds == {"empty"}:
        return {"state": "empty"}
    if "ready" in kinds:
        return {"state": "ready"}
    if "unknown" in kinds:
        return {"state": "unknown"}
    until = min(end for kind, end in states if kind == "limited")
    return {"state": "limited", "since": previous.get("since", stamp), "until": until}


def publish_pool(monitor):
    secret = monitor.env.get("LISTINGO_WORKBUDDY_API_KEY", "").strip()
    if not secret:
        return
    name = pool_key(secret)
    stamp = time.time()
    previous = monitor.store.get(name, {})
    if not 0 <= stamp - previous.get("at", 0) <= FRESH_SECONDS:
        previous = {}
    keys = monitor.api("/keys", timeout=2)["keys"]
    key = next((item for item in keys if item.get("secret") == secret), None)
    models = {}
    if valid_key(key):
        groups = set(key["groups"])
        rows = monitor.api("/overview", timeout=2)["accounts"]
        if not isinstance(rows, list):
            raise ValueError("Invalid panel snapshot")
        accounts = [a for a in rows if a.get("realm", "cn") == "cn" and groups.intersection(a.get("groups") or [])]
        for model in key.get("models") or []:
            model = model.removeprefix("cn:")
            prior = previous.get("models", {}).get(model, {})
            models[model] = classify(accounts, model, stamp, prior)
    monitor.store.put(name, {"at": stamp, "models": models})
