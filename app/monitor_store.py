"""Local gateway metrics and monitor mailbox. No prompts, tokens or raw responses."""
import asyncio
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
logger = logging.getLogger("uvicorn.error")


def now():
    return datetime.now(CST)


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
                result[channel][1] += count
                if outcome == "ok":
                    result[channel][0] += count
                if route:
                    result[route] += count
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
