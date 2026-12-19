"""Single-owner checkpoint with a renewable SQLite lease and fenced writes."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4


class LeaseLost(ValueError):
    """The current scheduler can no longer publish state."""


class RunStore:
    def __init__(self, directory: Path, seconds: int, resume: bool):
        self.path = directory / "scheduler.sqlite3"
        if self.path.is_symlink() or self.path.exists() != resume:
            raise ValueError("Missing or unexpected checkpoint")
        self.owner = uuid4().hex
        self.seconds = seconds
        self.stop = Event()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, owner TEXT, expires REAL, data TEXT)")
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT expires,data FROM state WHERE id=1").fetchone()
            if resume and (not row or row[0] > time.time() or not row[1]):
                raise ValueError("Run still leased or missing checkpoint")
            self.saved = json.loads(row[1]) if row else None
            if self.saved and self.saved["closed"]:
                raise ValueError("Run already closed")
            db.execute(
                "INSERT OR REPLACE INTO state VALUES(1,?,?,?)",
                (self.owner, time.time() + seconds, row[1] if row else None),
            )
        self.thread = Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    def _heartbeat(self) -> None:
        while not self.stop.wait(self.seconds / 3):
            if not self._update(None):
                return

    def _update(self, data: str | None) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            return (
                db.execute(
                    "UPDATE state SET expires=?, data=COALESCE(?,data) WHERE id=1 AND owner=? AND expires>?",
                    (now + self.seconds, data, self.owner, now),
                ).rowcount
                == 1
            )

    def save(self, state: dict) -> None:
        if not self._update(json.dumps(state, ensure_ascii=False)):
            raise LeaseLost("Run lease expired")

    def check(self) -> None:
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute(
                "SELECT 1 FROM state WHERE id=1 AND owner=? AND expires>?", (self.owner, time.time())
            ).fetchone():
                raise LeaseLost("Run lease expired")

    def release(self) -> None:
        self.stop.set()
        self.thread.join()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE state SET expires=0 WHERE id=1 AND owner=?", (self.owner,))
