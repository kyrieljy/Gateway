"""Listingo-only ledger. Integer nanoyuan, UTC+8, conservative holds on unknown billing."""
import re
import sqlite3
from contextlib import closing, contextmanager
from threading import Lock
from pathlib import Path
from uuid import uuid4

from .config import SSY_MINI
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


class LedgerError(GatewayError):
    """An accounting failure must never be mistaken for a disabled provider."""


class PaidBudget:
    """The provider and SQL identifiers come exclusively from these two classes."""

    def __init__(self, path, daily, input_rate, output_rate, inputs, outputs, price_model, model):
        self.lock = Lock()
        self.path = path
        self.daily = amount(daily) * 1_000_000
        self.input_rate = amount(input_rate)
        self.output_rate = amount(output_rate)
        self.inputs = inputs
        self.outputs = outputs
        self.mini = model == SEED_MINI
        self.configured = bool(self.path and self.daily and self.input_rate and self.output_rate
                               and price_model == model and model
                               and 0 < inputs <= 100_000_000 and 0 < outputs <= 100_000_000)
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
                extra = ", wb_reason TEXT NOT NULL" if self.provider == "shengsuanyun" else ""
                db.executescript(f"""
                    CREATE TABLE IF NOT EXISTS listingo_{self.provider}(
                        id TEXT PRIMARY KEY, day TEXT NOT NULL, started REAL NOT NULL,
                        trace TEXT NOT NULL, reason TEXT NOT NULL, held INTEGER NOT NULL, spent INTEGER{extra});
                    CREATE INDEX IF NOT EXISTS {self.provider}_day ON listingo_{self.provider}(day);
                    CREATE INDEX IF NOT EXISTS {self.provider}_pending ON listingo_{self.provider}(spent) WHERE spent IS NULL;
                """)
        except (OSError, sqlite3.Error):
            self.failed = True

    def totals(self, db, day):
        # Carry all outstanding reservations across midnight until reconciled.
        held = db.execute(f"SELECT coalesce(sum(held),0) FROM listingo_{self.provider} WHERE spent IS NULL").fetchone()[0]
        spent = db.execute(f"SELECT coalesce(sum(spent),0) FROM listingo_{self.provider} WHERE day=?", (day,)).fetchone()[0]
        return held, spent

    def reconciliation_status(self):
        # Dedicated administrator view. Do not expose trace IDs or read client data.
        unknown = dict(known=False, unresolved=None, overdue=None, prior_days=None)
        if not self.configured or self.failed:
            return unknown
        try:
            with self.connect() as db:
                moment = now()
                count, overdue, prior = db.execute(
                    f"SELECT count(*),count(CASE WHEN started<=? THEN 1 END),"
                    f"count(CASE WHEN day<? THEN 1 END) FROM listingo_{self.provider} WHERE spent IS NULL",
                    (moment.timestamp()-900, moment.date().isoformat())
                ).fetchone()
            return dict(known=True, unresolved=count, overdue=overdue, prior_days=prior)
        except (sqlite3.Error, OSError):
            return unknown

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

    def reserve(self, trace, reason, outputs, *, wb_reason=None):
        if not self.configured or self.failed:
            raise LedgerError(503, f"{self.provider}_disabled", "No verified price or budget store")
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
                    raise GatewayError(429, f"{self.provider}_budget_exhausted", "Insufficient daily failover budget")
                values = (ticket, day, dt.timestamp(), trace, reason, maximum)
                if self.provider == "shengsuanyun":
                    db.execute("INSERT INTO listingo_shengsuanyun VALUES(?,?,?,?,?,?,NULL,?)",
                               (*values, wb_reason))
                else:
                    db.execute("INSERT INTO listingo_ark VALUES(?,?,?,?,?,?,NULL)", values)
                return ticket, held + spent + maximum
        except (sqlite3.Error, OSError):
            raise LedgerError(503, f"{self.provider}_disabled", "Failover ledger unavailable") from None

    def release_unsent(self, ticket):
        try:
            with self.connect() as db, db:
                changed = db.execute(f"UPDATE listingo_{self.provider} SET spent=0 WHERE id=? AND spent IS NULL", (ticket,))
                if changed.rowcount != 1:
                    self.failed = True
                    return False
                return True
        except (sqlite3.Error, OSError):
            self.failed = True
            return False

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
                changed = db.execute(f"UPDATE listingo_{self.provider} SET spent=? WHERE id=? AND spent IS NULL AND held>=?",
                                     (cost, ticket, cost))
                return changed.rowcount == 1
        except (sqlite3.Error, OSError):
            self.failed = True
            return False


class ArkBudget(PaidBudget):
    provider = "ark"

    def __init__(self, s):
        super().__init__(s.monitor_db, s.ark_daily_cny, s.ark_input_per_million, s.ark_output_per_million,
                         s.ark_input_bound, s.ark_output_bound, s.ark_price_model, s.l2_model)


class ShengsuanyunBudget(PaidBudget):
    provider = "shengsuanyun"

    def __init__(self, s):
        super().__init__(s.monitor_db, s.ssy_daily_cny, s.ssy_input_per_million, s.ssy_output_per_million,
                         s.ssy_input_bound, s.ssy_output_bound, s.ssy_price_model, s.ssy_model)
        # Use explicitly approved ceiling rates, never Ark's tier thresholds.
        self.configured = (self.configured and s.ssy_model == SSY_MINI and self.inputs >= 262144
                           and self.outputs <= 128000 and self.input_rate >= 200 and self.output_rate >= 2000)
