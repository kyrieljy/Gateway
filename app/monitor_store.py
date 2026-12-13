"""Local gateway metrics and monitor mailbox. No prompts, tokens or raw responses."""
import asyncio
import hashlib
import json
import logging
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
logger = logging.getLogger("uvicorn.error")


def now():
    return datetime.now(CST)


def quota_key(secret):
    return "listingo_quota:" + hashlib.sha256(secret.encode()).hexdigest()


def read_quota(path, secret):
    if not secret or not Path(path).is_file():
        return None
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            row = db.execute("SELECT v FROM state WHERE k=?", (quota_key(secret),)).fetchone()
        quota = json.loads(row[0]) if row else None
        if quota and now().timestamp() - (quota.get("updated_at") or 0) > 600:
            quota = {"known": False, "updated_at": quota.get("updated_at")}
        return quota
    except (sqlite3.Error, ValueError, OSError):
        return None


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT, channel TEXT, outcome TEXT, route TEXT);
                CREATE INDEX IF NOT EXISTS events_day ON events(day,channel);
                CREATE TABLE IF NOT EXISTS jobs(name TEXT PRIMARY KEY, created INTEGER);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=2)
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, key, default=None):
        with self.db() as db:
            row = db.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, json.dumps(value)))

    def enqueue(self, name):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO jobs VALUES(?,unixepoch())", (name,))

    def record(self, channel, outcome, route="", day=None):
        with self.db() as db:
            db.execute("INSERT INTO events(day,channel,outcome,route) VALUES(?,?,?,?)",
                       (day or now().date().isoformat(), channel, outcome, route))

    def stats(self, day):
        result = {"wb": [0, 0], "gateway": [0, 0], "fallback": 0, "images": 0}
        with self.db() as db:
            for channel, outcome, route, count in db.execute(
                "SELECT channel,outcome,route,count(*) FROM events WHERE day=? GROUP BY 1,2,3", (day,)
            ):
                if channel not in ("wb", "gateway"):
                    continue
                result[channel][1] += count
                if outcome == "ok":
                    result[channel][0] += count
                if route in ("fallback", "images", "shengsuanyun"):
                    result[route] = result.get(route, 0) + count
        return result


class Recorder:
    def __init__(self, path):
        self.path = path
        self.store = None
        self.queue = asyncio.Queue(maxsize=10000)

    def emit(self, *event):
        try:
            self.queue.put_nowait((now().date().isoformat(), event))
        except asyncio.QueueFull:
            logger.error("Monitor queue full, event dropped")

    def write(self, day, event):
        if self.store is None:
            self.store = Store(self.path)
        self.store.record(*event, day=day)

    async def run(self):
        while True:
            item = await self.queue.get()
            try:
                if item is None:
                    return
                await asyncio.to_thread(self.write, *item)
            except (OSError, sqlite3.Error):
                logger.error("Monitor database unavailable")
            finally:
                self.queue.task_done()
