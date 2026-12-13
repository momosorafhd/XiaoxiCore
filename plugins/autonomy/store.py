"""Durable timers and idle state owned by the autonomy plugin."""
from datetime import datetime, timedelta, timezone
import json
import sqlite3

from xixi_core.platform.errors import PlatformError
from xixi_core.privacy import private_sqlite


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def iso_time(timestamp):
    return (EPOCH + timedelta(seconds=timestamp)).isoformat()


class Store:
    def __init__(self, path):
        private_sqlite(path)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS wakeups(
                    id TEXT PRIMARY KEY, created_by TEXT NOT NULL, session_id TEXT NOT NULL,
                    target TEXT NOT NULL, note TEXT NOT NULL, channel TEXT NOT NULL, peer TEXT NOT NULL,
                    due_at REAL NOT NULL, created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                    fired_at REAL, request_payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS wakeups_pending ON wakeups(due_at, id) WHERE status='pending';
                CREATE INDEX IF NOT EXISTS wakeups_recent ON wakeups(session_id, created_at);
            """)
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, json.dumps(value)))

    def pending_count(self):
        return self.db.execute("SELECT count(*) FROM wakeups WHERE status='pending'").fetchone()[0]

    def schedule(self, wakeup_id, creator, session_id, target, note, origin, now, payload, due_time, config):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute("SELECT * FROM wakeups WHERE id=?", (wakeup_id,)).fetchone()
            if prior:
                if (creator, session_id, payload) != (prior["created_by"], prior["session_id"], prior["request_payload"]):
                    raise PlatformError("wakeup_request_conflict", "同一工具调用编号对应不同闹钟", 409)
                return self.present(prior)
            if self.pending_count() >= config["wakeupMaxPending"]:
                raise PlatformError("wakeup_pending_limit", f"待触发闹钟已满（{config['wakeupMaxPending']} 个）", 409)
            recent = self.db.execute("SELECT count(*) FROM wakeups WHERE session_id=? AND created_at>?",
                                     (session_id, now - config["wakeupRateWindowSeconds"])).fetchone()[0]
            if recent >= config["wakeupMaxPerWindow"]:
                raise PlatformError("wakeup_rate_limit", "当前会话短时间内设定的闹钟过多，请稍后再试", 409)
            due = due_time()
            self.db.execute("""INSERT INTO wakeups
                (id, created_by, session_id, target, note, channel, peer, due_at, created_at, request_payload)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (wakeup_id, creator, session_id, target, note, origin["channel"], origin["peer"], due, now, payload))
            return self.present(self.db.execute("SELECT * FROM wakeups WHERE id=?", (wakeup_id,)).fetchone())

    @staticmethod
    def present(row):
        return {"wakeupId": row["id"], "createdBy": row["created_by"], "target": row["target"],
                "note": row["note"], "dueAt": iso_time(row["due_at"]), "createdAt": iso_time(row["created_at"]),
                "status": row["status"], "firedAt": iso_time(row["fired_at"]) if row["fired_at"] is not None else None}

    def list(self, status, limit, offset):
        if status == "pending":
            rows = self.db.execute("""SELECT * FROM wakeups WHERE status='pending'
                ORDER BY due_at,id LIMIT ? OFFSET ?""", (limit + 1, offset)).fetchall()
        else:
            rows = self.db.execute("SELECT * FROM wakeups ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                                   (limit + 1, offset)).fetchall()
        return {"items": [self.present(row) for row in rows[:limit]],
                "nextOffset": offset + limit if len(rows) > limit else None}

    def cancel(self, wakeup_id):
        with self.db:
            row = self.db.execute("SELECT status FROM wakeups WHERE id=?", (wakeup_id,)).fetchone()
            if not row:
                raise PlatformError("wakeup_not_found", "找不到该闹钟", 404)
            if row["status"] not in {"pending", "cancelled"}:
                raise PlatformError("wakeup_not_pending", "闹钟已触发或过期", 409)
            self.db.execute("UPDATE wakeups SET status='cancelled' WHERE id=?", (wakeup_id,))
        return {"wakeupId": wakeup_id, "status": "cancelled"}

    def due(self, now):
        return [row[0] for row in self.db.execute(
            "SELECT id FROM wakeups WHERE status='pending' AND due_at<=? ORDER BY due_at,id", (now,))]

    def pending(self, wakeup_id):
        return self.db.execute("SELECT * FROM wakeups WHERE id=? AND status='pending'", (wakeup_id,)).fetchone()

    def settle(self, wakeup_id, status, fired_at=None):
        with self.db:
            self.db.execute("UPDATE wakeups SET status=?,fired_at=? WHERE id=?", (status, fired_at, wakeup_id))
