"""The assistant's queue, delivery ledger, and lifecycle record."""
from datetime import datetime, timezone
import json
import math
import sqlite3
from typing import NamedTuple


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def message_record(value):
    if not isinstance(value, dict):
        raise ValueError("消息需要是对象")
    for field in ("id", "channel", "peer"):
        item = value.get(field)
        limit = 100 if field == "channel" else 300
        if not isinstance(item, str) or not item.strip() or len(item) > limit:
            raise ValueError(f"消息 {field} 需要 1—{limit} 字符的字符串")
    timestamp = value.get("time")
    if (isinstance(timestamp, bool) or not isinstance(timestamp, (int, float))
            or not 0 <= timestamp < 253402300800 or not math.isfinite(timestamp)):
        raise ValueError("消息 time 需要是 Unix 秒")
    text = value.get("text", "")
    attachments = value.get("attachments", [])
    if not isinstance(text, str) or not isinstance(attachments, list):
        raise ValueError("消息 text 需要是字符串，attachments 需要是数组")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    record = {key: value[key] for key in ("id", "channel", "peer", "time")}
    record.update(text=text, attachments=attachments, receivedAt=datetime.now(timezone.utc).isoformat())
    reply = value.get("replyTo")
    if not isinstance(reply, dict):
        for attachment in attachments:
            if not isinstance(attachment, dict) or attachment.get("type") != "reply":
                continue
            data = attachment.get("data")
            if isinstance(data, dict) and data.get("id") is not None:
                reply = {"messageId": str(data["id"]), **{key: data[key] for key in ("sentAt", "text") if data.get(key)}}
                break
    if isinstance(reply, dict):
        reply = dict(reply)
        if isinstance(reply.get("text"), str):
            reply["text"] = reply["text"].replace("\r\n", "\n").replace("\r", "\n")
        record["replyTo"] = reply
    return json.loads(encode(record).encode("utf-8"))


class Material(NamedTuple):
    order: int
    message: dict
    reply: str | None
    input_ref: str | None
    reply_ref: str | None
    reply_at: float | None
    include_input: bool = True


class Store:
    """All access is serialized by the assistant's condition lock."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY,
                    channel TEXT NOT NULL,
                    peer TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    order_no INTEGER UNIQUE,
                    status TEXT NOT NULL DEFAULT 'queued',
                    startup TEXT,
                    reply TEXT,
                    reply_at REAL,
                    input_ref TEXT,
                    reply_ref TEXT,
                    recovery_announced INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(channel, peer, message_id)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    request_id TEXT PRIMARY KEY, input_id TEXT NOT NULL, session_id TEXT NOT NULL,
                    order_no INTEGER NOT NULL, channel TEXT NOT NULL, peer TEXT NOT NULL, body TEXT NOT NULL,
                    status TEXT NOT NULL, receipt TEXT, sent_at REAL, reply_ref TEXT, error TEXT
                );
                CREATE TABLE IF NOT EXISTS emergency_notifications (
                    session_id TEXT NOT NULL, input_id TEXT NOT NULL,
                    status TEXT NOT NULL, attempted_at REAL NOT NULL,
                    PRIMARY KEY(session_id,input_id)
                );
                CREATE TABLE IF NOT EXISTS think_inputs (
                    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued'
                );
                UPDATE think_inputs SET status='interrupted' WHERE status='started';
                UPDATE think_inputs SET status='interrupted' WHERE status='queued'
                    AND json_extract(payload,'$.kind')='sleep_wrapup';
                CREATE INDEX IF NOT EXISTS think_queue ON think_inputs(status,seq);
                UPDATE emergency_notifications SET status='unknown' WHERE status='sending';
                CREATE INDEX IF NOT EXISTS deliveries_order ON deliveries(order_no,status);
                CREATE INDEX IF NOT EXISTS deliveries_sent_at ON deliveries(sent_at) WHERE status='sent';
                UPDATE deliveries SET status='unknown',error='进程中断，发送结果待核实，勿自动重发'
                    WHERE status='sending';
                CREATE INDEX IF NOT EXISTS messages_status_order ON messages(status, order_no);
            """)
            fields = {row["name"] for row in self.db.execute("PRAGMA table_info(messages)")}
            if "reply_at" not in fields:
                self.db.execute("ALTER TABLE messages ADD COLUMN reply_at REAL")
            if "recovery_announced" not in fields:
                self.db.execute("ALTER TABLE messages ADD COLUMN recovery_announced INTEGER NOT NULL DEFAULT 0")
            delivery_fields = {row["name"] for row in self.db.execute("PRAGMA table_info(deliveries)")}
            if "daily_synced" not in delivery_fields:
                self.db.execute("ALTER TABLE deliveries ADD COLUMN daily_synced INTEGER NOT NULL DEFAULT 0")
            emergency_fields = {row["name"] for row in self.db.execute("PRAGMA table_info(emergency_notifications)")}
            if "think_body" not in emergency_fields:
                self.db.execute("ALTER TABLE emergency_notifications ADD COLUMN think_body TEXT")
            if "daily_synced" not in emergency_fields:
                self.db.execute("ALTER TABLE emergency_notifications ADD COLUMN daily_synced INTEGER NOT NULL DEFAULT 0")
            if self.get("last_owner_message_at", False) is False:
                latest = self.db.execute("""SELECT payload FROM messages
                    WHERE COALESCE(json_extract(payload,'$.source'),'owner')='owner'
                    ORDER BY json_extract(payload,'$.time') DESC,seq DESC LIMIT 1""").fetchone()
                if latest:
                    with self.db:
                        self._record_owner(json.loads(latest["payload"]))
                else:
                    self.update(last_owner_message_at=None)
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT data FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["data"]) if row else default

    def _put(self, key, data):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, encode(data)))

    def update(self, **values):
        with self.db:
            for key, value in values.items():
                self._put(key, value)

    def begin(self, now):
        previous = self.get("runtime", {})
        stopped_at = previous.get("stopped_at")
        estimated = stopped_at is None and previous.get("last_alive_at") is not None
        if estimated:
            stopped_at = previous["last_alive_at"]
        window = {
            "stopped_at": stopped_at,
            "started_at": now,
            "duration_seconds": max(0, now - stopped_at) if stopped_at is not None else None,
            "estimated": estimated,
        }
        with self.db:
            interrupted = self.db.execute(
                "UPDATE messages SET status='interrupted' WHERE status='started'"
            ).rowcount
            self._release_held(self._next_order())
            self._put("desired_running", True)
            self._put("runtime", {"started_at": now, "last_alive_at": now, "stopped_at": None})
            self._put("last_outage", window if stopped_at is not None else None)
            self._put("startup_unread", {"state": "pulling", "count": 0, "window": window})
        return window, interrupted

    def _next_order(self):
        return self.db.execute("SELECT COALESCE(MAX(order_no),0) + 1 FROM messages").fetchone()[0]

    def enqueue(self, message, *, hold, owner_received_at=None):
        with self.db:
            order = None if hold else self._next_order()
            inserted = self.db.execute(
                """INSERT INTO messages(channel,peer,message_id,payload,order_no) VALUES (?,?,?,?,?)
                ON CONFLICT(channel,peer,message_id) DO NOTHING""",
                (message["channel"], message["peer"], message["id"], encode(message), order),
            ).rowcount
            if inserted:
                self._record_owner(message, received_at=owner_received_at)
        return bool(inserted)

    def _record_owner(self, message, *, received_at=None):
        if message.get("source", "owner") != "owner":
            return
        latest = self.get("last_owner_message_at")
        if latest is None or message["time"] >= latest:
            self._put("last_owner_message_at", message["time"])
            self._put("last_owner_origin", {key: message[key] for key in ("channel", "peer")})
            prior_cutoff = self.get("last_owner_reply_cutoff", latest)
            cutoff = message["time"] if received_at is None else received_at
            self._put("last_owner_reply_cutoff", max(cutoff, prior_cutoff) if prior_cutoff is not None else cutoff)

    def unreplied_outbound(self, owner_at):
        cutoff = self.get("last_owner_reply_cutoff", owner_at)
        return self.db.execute("""SELECT count(*),max(sent_at) FROM deliveries
            WHERE status='sent' AND sent_at>?""", (cutoff or 0,)).fetchone()

    def _release_held(self, order):
        rows = self.db.execute(
            "SELECT seq FROM messages WHERE order_no IS NULL ORDER BY seq"
        ).fetchall()
        self.db.executemany("UPDATE messages SET order_no=? WHERE seq=?",
                            [(order + offset, row["seq"]) for offset, row in enumerate(rows)])

    def finish_pull(self, messages, window, *, retry=False, error=None, cancelled=False, failures=None):
        with self.db:
            order = self._next_order()
            count = 0
            startup = None if window.get("reconnect") else encode(window)
            for message in messages:
                # A held realtime copy belongs to this window after verification by the pull.
                # Copies already admitted to ordinary work keep their original work type.
                changed = self.db.execute(
                    """INSERT INTO messages(channel,peer,message_id,payload,order_no,startup)
                    VALUES (?,?,?,?,?,?) ON CONFLICT(channel,peer,message_id) DO UPDATE SET
                    order_no=excluded.order_no, startup=excluded.startup,
                    payload=json_set(excluded.payload,'$.receivedAt',COALESCE(json_extract(messages.payload,'$.receivedAt'),
                                                                          json_extract(excluded.payload,'$.receivedAt')))
                    WHERE messages.order_no IS NULL""",
                    (message["channel"], message["peer"], message["id"], encode(message), order + count, startup),
                ).rowcount
                count += changed
                if changed:
                    self._record_owner(message)
            self._release_held(order + count)
            state = "cancelled" if cancelled else "failed" if error else "queued" if count else "empty"
            if window["stopped_at"] is None and not error and not cancelled:
                state = "first_start"
            status = {"state": state, "count": count, "window": window}
            pending = self.get("failed_windows", [])
            legacy = self.get("failed_window")
            if not pending and legacy:
                pending.append(legacy)
            if retry and window in pending:
                pending.remove(window)
            if error or cancelled:
                status["error"] = error or "补收已中断"
                failed = dict(window)
                if failures:
                    status["accounts"] = failures
                    failed["accounts"] = list(failures)
                if failed not in pending:
                    pending.append(failed)
            self._put("failed_windows", pending)
            self._put("failed_window", pending[0] if pending else None)
            self._put("startup_unread", status)
        return count

    def queued(self):
        return self.db.execute("SELECT COUNT(*) FROM messages WHERE status='queued'").fetchone()[0]

    def has_queued_owner(self):
        return bool(self.db.execute(
            """SELECT 1 FROM messages WHERE status='queued' AND order_no IS NOT NULL
            AND COALESCE(json_extract(payload,'$.source'),'owner')='owner' LIMIT 1"""
        ).fetchone())

    def queued_think(self):
        return self.db.execute("SELECT COUNT(*) FROM think_inputs WHERE status='queued'").fetchone()[0]

    def autonomy_event_time(self, message, target):
        if target == "think":
            row = self.db.execute("SELECT payload FROM think_inputs WHERE id=?", (message["id"],)).fetchone()
        else:
            row = self.db.execute("SELECT payload FROM messages WHERE channel=? AND peer=? AND message_id=?",
                                  (message["channel"], message["peer"], message["id"])).fetchone()
        return json.loads(row[0])["time"] if row else None

    def enqueue_think(self, message):
        with self.db:
            prior = self.db.execute("SELECT payload FROM think_inputs WHERE id=?", (message["id"],)).fetchone()
            if prior:
                saved = json.loads(prior["payload"])
                if saved != dict(message, time=saved["time"], receivedAt=saved["receivedAt"]):
                    raise ValueError("同一个内部消息编号对应不同内容")
                return False
            self.db.execute("INSERT INTO think_inputs(id,payload) VALUES (?,?)", (message["id"], encode(message)))
        return True

    def claim_think(self):
        with self.db:
            row = self.db.execute(
                "SELECT * FROM think_inputs WHERE status='queued' ORDER BY seq LIMIT 1"
            ).fetchone()
            if row:
                self.db.execute("UPDATE think_inputs SET status='started' WHERE seq=?", (row["seq"],))
                return json.loads(row["payload"])
        return None

    def finish_think(self, input_id, status, *, count_input):
        with self.db:
            self.db.execute("UPDATE think_inputs SET status=? WHERE id=?", (status, input_id))
            if count_input:
                self._put("think_turns_since_handoff", self.get("think_turns_since_handoff", 0) + 1)

    def latest_think_settled(self):
        row = self.db.execute(
            "SELECT max(seq) FROM think_inputs WHERE status IN ('completed','failed','interrupted')"
        ).fetchone()
        return row[0] or 0

    def unsynced_think_notifications(self):
        return self.db.execute("""SELECT request_id AS id, body, 'QQ' AS channel, sent_at AS sent
            FROM deliveries WHERE order_no=0 AND status='sent' AND daily_synced=0
            UNION ALL
            SELECT rowid,think_body,'ntfy',attempted_at FROM emergency_notifications
            WHERE think_body IS NOT NULL AND status='accepted' AND daily_synced=0
            ORDER BY sent,id""").fetchall()

    def claim_batch(self, limits, *, owner_first=False, steer_origin=None):
        scope = "" if steer_origin is None else """AND channel=? AND peer=? AND startup IS NULL
            AND COALESCE(json_extract(payload,'$.source'),'owner')='owner'"""
        rows = self.db.execute(
            f"""SELECT * FROM messages WHERE status='queued' AND order_no IS NOT NULL {scope}
            ORDER BY CASE WHEN ? AND COALESCE(json_extract(payload,'$.source'),'owner')='owner' THEN 0 ELSE 1 END,
            order_no LIMIT ?""", (*(steer_origin or ()), owner_first, limits["maxBatchMessages"]),
        ).fetchall()
        if not rows:
            return None
        first = rows[0]
        group = (first["channel"], first["peer"], first["startup"])
        messages, orders, size = [], [], 0
        for row in rows:
            if (row["channel"], row["peer"], row["startup"]) != group:
                break
            message = json.loads(row["payload"])
            if orders and (message.get("source", "owner") != "owner" or messages[0].get("source", "owner") != "owner"):
                break
            message_chars = len(row["payload"])
            if orders and size + message_chars > limits["maxBatchChars"]:
                break
            orders.append(row["order_no"])
            messages.append(message)
            size += message_chars

        window = json.loads(first["startup"]) if first["startup"] else None
        context = {}
        with self.db:
            self.db.executemany("UPDATE messages SET status='started' WHERE order_no=?",
                                [(order,) for order in orders])
            if window is not None:
                previous = self.get("startup_batch", {})
                number = previous["number"] + 1 if previous.get("window") == window else 1
                self._put("startup_batch", {"window": window, "number": number})
                context.update(shutdown=window, batch_number=number)
        return orders, messages, context

    def finish_batch(self, orders, status, reply, references, *, executed, reply_at=None, recovery_orders=(), synced=(),
                     reply_order=None, interrupted=()):
        with self.db:
            self.db.executemany("UPDATE messages SET status=? WHERE order_no=?",
                                [(status, order) for order in orders])
            self.db.executemany("UPDATE messages SET status='interrupted' WHERE order_no=?",
                                [(order,) for order in interrupted])
            if reply is not None:
                self.db.execute("UPDATE messages SET reply=?,reply_at=? WHERE order_no=?", (reply, reply_at, reply_order or orders[-1]))
            self.db.executemany("UPDATE messages SET input_ref=?,reply_ref=? WHERE order_no=?",
                                [(input_ref, reply_ref, order) for order, (input_ref, reply_ref) in references.items()])
            if executed:
                self.db.executemany("UPDATE deliveries SET daily_synced=1 WHERE request_id=?",
                                    ((row["id"],) for row in synced if row["channel"] == "QQ"))
                self.db.executemany("UPDATE emergency_notifications SET daily_synced=1 WHERE rowid=?",
                                    ((row["id"],) for row in synced if row["channel"] == "ntfy"))
                self.db.executemany("UPDATE messages SET recovery_announced=1 WHERE order_no=?",
                                    [(order,) for order in recovery_orders])
                self._put("handoff", None)
                self._put("selected_originals", [])
                placeholders = ",".join("?" for _ in orders)
                owner_count = self.db.execute(
                    f"""SELECT count(*) FROM messages WHERE order_no IN ({placeholders})
                    AND status<>'interrupted' AND COALESCE(json_extract(payload,'$.source'),'owner')='owner'""",
                    orders,
                ).fetchone()[0]
                if owner_count:
                    self._put("turns_since_handoff", self.get("turns_since_handoff", 0) + owner_count)

    def deliveries(self, order, turn=None):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM deliveries WHERE order_no=? AND (? IS NULL OR input_id=?) ORDER BY rowid", (order, turn, turn))]

    def reserve_delivery(self, request, turn, session, order, message, text):
        with self.db:
            self.db.execute("""INSERT INTO deliveries(request_id,input_id,session_id,order_no,channel,peer,body,status)
                VALUES (?,?,?,?,?,?,?,'sending')""",
                (request, turn, session, order, message["channel"], message["peer"], text))

    def settle_delivery(self, request, status, receipt=None, at=None, error=None):
        with self.db:
            self.db.execute("UPDATE deliveries SET status=?,receipt=?,sent_at=?,error=? WHERE request_id=?",
                            (status, receipt, at, error, request))

    def link_delivery(self, request, order, source, reply):
        with self.db:
            self.db.execute("UPDATE deliveries SET reply_ref=? WHERE request_id=?", (reply, request))
            self.db.execute("UPDATE messages SET input_ref=?,reply_ref=? WHERE order_no=?", (source, reply, order))

    def reserve_emergency(self, session, turn, now, *, think_body=None):
        with self.db:
            prior = self.db.execute("SELECT status FROM emergency_notifications WHERE session_id=? AND input_id=?",
                                    (session, turn)).fetchone()
            if prior:
                return prior["status"]
            self.db.execute("""INSERT INTO emergency_notifications(session_id,input_id,status,attempted_at,think_body)
                VALUES (?,?,'sending',?,?)""", (session, turn, now, think_body))
            return None

    def finish_emergency(self, session, turn, status):
        with self.db:
            self.db.execute("UPDATE emergency_notifications SET status=? WHERE session_id=? AND input_id=?",
                            (status, session, turn))

    def pending_archives(self):
        return [(r[0], json.loads(r[1])) for r in self.db.execute("""
            SELECT DISTINCT m.order_no,m.payload FROM messages m JOIN deliveries d ON d.order_no=m.order_no
            WHERE d.status='sent' AND d.reply_ref IS NULL ORDER BY m.order_no""")]

    def pending_recovery(self, channel, peer, before_order):
        return self.db.execute("""
            SELECT order_no,message_id FROM messages WHERE channel=? AND peer=? AND order_no<?
            AND recovery_announced=0 AND status IN ('interrupted','skipped') ORDER BY order_no DESC
        """, (channel, peer, before_order)).fetchall()

    def skip_input(self, channel, peer, message_id):
        with self.db:
            row = self.db.execute("SELECT status,payload FROM messages WHERE channel=? AND peer=? AND message_id=?",
                                  (channel, peer, message_id)).fetchone()
            if row is None:
                return None
            if row["status"] == "skipped":
                return "skipped"
            status = row["status"]
            if status in {"queued", "failed", "interrupted"} and json.loads(row["payload"]).get("source", "owner") == "owner":
                self.db.execute("UPDATE messages SET status='skipped' WHERE channel=? AND peer=? AND message_id=?",
                                (channel, peer, message_id))
                return "skipped"
            return status

    def latest_settled(self):
        return self.db.execute(
            """SELECT COALESCE(MAX(order_no),0) FROM messages
            WHERE status IN ('completed','failed') OR (status='interrupted' AND input_ref IS NOT NULL)"""
        ).fetchone()[0]

    def material_after(self, cursor, limit=-1):
        return list(self._material_rows(cursor, limit))

    def _material_rows(self, cursor, limit=-1):
        rows = self.db.execute("""
            SELECT * FROM messages WHERE order_no>? AND (status IN ('completed','failed') OR
                (status='interrupted' AND input_ref IS NOT NULL))
            ORDER BY order_no LIMIT ?""", (cursor, limit))
        for row in rows:
            order, msg = row["order_no"], json.loads(row["payload"])
            sent = [d for d in self.deliveries(order) if d["status"] == "sent"]
            if not sent:
                yield Material(order, msg, row["reply"], row["input_ref"], row["reply_ref"], row["reply_at"])
            for index, d in enumerate(sent):
                yield Material(order, msg, d["body"], row["input_ref"], d["reply_ref"], d["sent_at"], index == 0)

    def missing_reply_dates(self):
        return self.db.execute("SELECT order_no,reply_ref FROM messages WHERE reply IS NOT NULL AND reply_ref IS NOT NULL AND reply_at IS NULL").fetchall()

    def save_reply_dates(self, times):
        with self.db:
            self.db.executemany("UPDATE messages SET reply_at=? WHERE order_no=? AND reply_at IS NULL", times)

    @staticmethod
    def _source_days(sent_at, reply_at, has_reply, zone):
        input_day = datetime.fromtimestamp(sent_at, zone).date().isoformat()
        reply_day = None
        if has_reply:
            reply_day = datetime.fromtimestamp(reply_at, zone).date().isoformat() if reply_at is not None else input_day
        return input_day, reply_day

    def _dream_progress(self, zone):
        legacy = self.get("dream_cursor", 0)
        progress = self.get(f"dream_coverage:{zone}", {})
        progress["floor"] = max(progress.get("floor", legacy), legacy)
        progress.setdefault("days", {})
        progress.setdefault("attempts", {})
        progress.setdefault("attempt_order", None)
        return progress

    def dream_material(self, zone, limit=0, *, automatic, today=None):
        day = today or datetime.now(zone).date().isoformat()
        progress = self._dream_progress(zone)
        floor = max(progress["floor"], progress["days"].get(day, 0))
        # The assistant stores delivery metadata. The model reads the corresponding
        # bodies independently from Library through the dream dialogue tool.
        rows = self.db.execute("""
            WITH eligible AS (
                SELECT m.* FROM messages m
                WHERE order_no>? AND (status IN ('completed','failed') OR (status='interrupted' AND input_ref IS NOT NULL))
            ), refs AS (
                SELECT order_no,input_ref AS ref,json_extract(payload,'$.time') AS stamp,0 AS side,0 AS seq
                FROM eligible
                UNION ALL
                SELECT m.order_no,d.reply_ref,d.sent_at,1,d.rowid FROM eligible m
                JOIN deliveries d ON d.order_no=m.order_no AND d.status='sent'
                UNION ALL
                SELECT order_no,reply_ref,COALESCE(reply_at,json_extract(payload,'$.time')),1,0
                FROM eligible m WHERE reply IS NOT NULL AND NOT EXISTS
                    (SELECT 1 FROM deliveries d WHERE d.order_no=m.order_no AND d.status='sent')
            )
            SELECT order_no, ref, stamp FROM refs WHERE ref IS NOT NULL ORDER BY order_no,side,seq
        """, (floor,))
        chosen, orders = {}, set()
        for order, ref, stamp in rows:
            if stamp is None or datetime.fromtimestamp(stamp, zone).date().isoformat() != day:
                continue
            if limit and order not in orders and len(orders) >= limit:
                break
            orders.add(order)
            chosen.setdefault(ref, (stamp, order))
        if not chosen:
            return None
        end = max(orders)
        if automatic and progress.get("attempt_day") == day and progress["attempt_order"] == end:
            return None
        return day, end, tuple(sorted(chosen, key=lambda ref: chosen[ref][0]))

    def start_dream(self, zone, day, last_order):
        progress = self._dream_progress(zone)
        progress["attempt_day"] = day
        progress["attempt_order"] = last_order
        self.update(**{f"dream_coverage:{zone}": progress})

    def finish_dream(self, zone, day, last_order, now, **handoff):
        progress = self._dream_progress(zone)
        progress["days"][day] = max(progress["days"].get(day, 0), last_order)
        progress["attempt_day"] = None
        progress["attempt_order"] = None
        self.update(last_dream_at=now, **{f"dream_coverage:{zone}": progress}, **handoff)
