"""Listingo-only ledger. Integer nanoyuan, UTC+8, conservative holds on unknown billing."""
import re
import sqlite3
from contextlib import closing, contextmanager
from threading import Lock
from pathlib import Path
from uuid import uuid4

from .errors import GatewayError
from .monitor_store import now

UNIT = 1_000_000_000
SEED_MINI = "doubao-seed-2-0-mini-260428"


def mini_cost(inp, out):
    # Ark standard online, non-audio. Use conservative decimal K thresholds and
    # uncached prices even when a request received a cache discount.
    multiplier = 1 if inp <= 32_000 else 2 if inp <= 128_000 else 4
    return multiplier * (inp * 200 + out * 2000)


def amount(value):
    # Price in thousandths of CNY per million = nanoyuan per token.
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?", value):
        return 0
    whole, _, fraction = value.partition(".")
    return int(whole) * 1000 + int(fraction.ljust(3, "0"))


class ArkBudget:
    def __init__(self, settings):
        self.lock = Lock()
        self.path = settings.monitor_db
        self.daily = amount(settings.ark_daily_cny) * 1_000_000
        self.input_rate = amount(settings.ark_input_per_million)
        self.output_rate = amount(settings.ark_output_per_million)
        self.inputs = settings.ark_input_bound
        self.outputs = settings.ark_output_bound
        self.mini = settings.l2_model == SEED_MINI
        self.configured = bool(self.path and self.daily and self.input_rate and self.output_rate
                               and settings.ark_price_model == settings.l2_model
                               and 0 < self.inputs <= 100_000_000 and 0 < self.outputs <= 100_000_000)
        if self.mini and (self.input_rate != 800 or self.output_rate != 8000
                          or self.inputs < 224 * 1024 or self.outputs > 128 * 1024):
            self.configured = False
        self.failed = False

    @contextmanager
    def connect(self):
        # Serialize short ledger operations in the worker pool, never the HTTP calls.
        with self.lock, closing(sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=rw",
                                               uri=True, timeout=2)) as db:
            yield db

    def initialize(self):
        if not self.configured:
            return
        try:
            with self.connect() as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS listingo_ark(
                        id TEXT PRIMARY KEY, day TEXT NOT NULL, started REAL NOT NULL,
                        trace TEXT NOT NULL, reason TEXT NOT NULL, held INTEGER NOT NULL, spent INTEGER);
                    CREATE INDEX IF NOT EXISTS ark_day ON listingo_ark(day);
                    CREATE INDEX IF NOT EXISTS ark_pending ON listingo_ark(spent) WHERE spent IS NULL;
                """)
        except (OSError, sqlite3.Error):
            self.failed = True

    def totals(self, db, day):
        # Carry all outstanding reservations across midnight until reconciled.
        held = db.execute("SELECT coalesce(sum(held),0) FROM listingo_ark WHERE spent IS NULL").fetchone()[0]
        spent = db.execute("SELECT coalesce(sum(spent),0) FROM listingo_ark WHERE day=?", (day,)).fetchone()[0]
        return held, spent

    def status(self):
        base = dict(daily_cny=self.daily / UNIT, known=False, reserved_cny=None, spent_cny=None, remaining_cny=None)
        if not self.configured or self.failed:
            return base
        try:
            day = now().date().isoformat()
            with self.connect() as db:
                db.execute("BEGIN")
                held, spent = self.totals(db, day)
            return dict(base, known=True, day=day, reserved_cny=held / UNIT, spent_cny=spent / UNIT,
                        remaining_cny=max(0, self.daily - held - spent) / UNIT)
        except (sqlite3.Error, OSError):
            return base

    def reserve(self, trace, reason, outputs):
        if not self.configured or self.failed:
            raise GatewayError(503, "ark_disabled", "No verified price or budget store")
        if not 0 < outputs <= self.outputs:
            raise GatewayError(400, "invalid_request", "Requested output exceeds failover limit")
        maximum = self.inputs * self.input_rate + outputs * self.output_rate
        ticket = uuid4().hex
        try:
            with self.connect() as db, db:
                db.execute("BEGIN IMMEDIATE")
                dt = now()
                day = dt.date().isoformat()
                held, spent = self.totals(db, day)
                if held + spent + maximum > self.daily:
                    raise GatewayError(429, "ark_budget_exhausted", "Insufficient daily failover budget")
                db.execute("INSERT INTO listingo_ark VALUES(?,?,?,?,?,?,NULL)",
                           (ticket, day, dt.timestamp(), trace, reason, maximum))
                return ticket, held + spent + maximum
        except (sqlite3.Error, OSError):
            raise GatewayError(503, "ark_disabled", "Failover ledger unavailable") from None

    def release_unsent(self, ticket):
        try:
            with self.connect() as db, db:
                db.execute("UPDATE listingo_ark SET spent=0 WHERE id=? AND spent IS NULL", (ticket,))
        except (sqlite3.Error, OSError):
            self.failed = True

    def settle(self, ticket, usage, outputs):
        if not usage or not all(type(usage.get(k)) is int and usage[k] >= 0
                                for k in ("prompt_tokens", "completion_tokens", "total_tokens")):
            return False
        inp, out = usage["prompt_tokens"], usage["completion_tokens"]
        if inp <= 0 or out <= 0 or inp + out != usage["total_tokens"]:
            return False
        if inp > self.inputs or out > outputs:
            self.failed = True
            return False
        cost = mini_cost(inp, out) if self.mini else inp * self.input_rate + out * self.output_rate
        try:
            with self.connect() as db, db:
                changed = db.execute("UPDATE listingo_ark SET spent=? WHERE id=? AND spent IS NULL AND held>=?",
                                     (cost, ticket, cost))
                return changed.rowcount == 1
        except (sqlite3.Error, OSError):
            self.failed = True
            return False
