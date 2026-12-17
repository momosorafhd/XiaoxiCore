"""Idle activity and self-scheduled wakeups for the assistant."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
import re
import threading
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

from xixi_core.platform.errors import PlatformError

from .store import EPOCH, Store, iso_time


DEFAULTS = {
    "idleEnabled": True,
    "firstIdleSeconds": 1800,
    "idleIntervalSeconds": 1800,
    "checkIntervalSeconds": 15,
    "wakeupMaxPending": 1000,
    "wakeupMinDelayMinutes": 1,
    "wakeupGraceSeconds": 21600,
    "wakeupRateWindowSeconds": 600,
    "wakeupMaxPerWindow": 5,
    "timezone": "Asia/Shanghai",
}
KINDS = ("daily", "think")
MAX_IDLE_TICKS = 2
IDLE_WINDOW_SECONDS = 2 * 3600
WAKEUP_ID = re.compile(r"wakeup-[0-9a-f]{64}")
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})")


class Plugin:
    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - DEFAULTS.keys():
            raise ValueError("自主活动配置包含未知字段")
        for key, value in config.items():
            if type(value) is not type(DEFAULTS[key]):
                raise ValueError(f"{key} 的类型无效")
            if type(value) is int and not 0 < value <= threading.TIMEOUT_MAX:
                raise ValueError(f"{key} 需要正整数")
        if "timezone" in config:
            try:
                ZoneInfo(config["timezone"])
            except (KeyError, ValueError) as exc:
                raise ValueError("timezone 需要有效时区，例如 Asia/Shanghai") from exc

    def __init__(self):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._store = None
        self._clock = time.time

    def start(self, context):
        self.validate_config(context.config)
        self._context = context
        self._config = {**DEFAULTS, **context.config}
        self._zone = ZoneInfo(self._config["timezone"])
        self._store = Store(context.data_dir / "autonomy.sqlite3")
        context.services.provide("autonomy", self)
        for method, path, handler in (
            ("GET", "/status", lambda _: self.status()),
            ("POST", "/mark-contact", lambda _: self.mark_contact()),
            ("POST", "/pause", lambda _: self.pause(True)),
            ("POST", "/resume", lambda _: self.pause(False)),
            ("POST", "/trigger-idle", lambda _: self.trigger_idle()),
            ("GET", "/wakeups", self._http_list),
            ("DELETE", "/wakeups", lambda request: self.wakeup_cancel({"wakeupId": request.view_args.get("wakeup_id")})),
        ):
            context.http.register(method, path, handler)
        self._thread = threading.Thread(target=self._run, name="xixi-autonomy", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        if self._store is not None:
            self._store.close()

    def _assistant(self):
        return self._context.services.get("assistant")

    def _run(self):
        while not self._stop.wait(self._config["checkIntervalSeconds"]):
            try:
                self._tick()
            except PlatformError as exc:
                if exc.code != "service_unavailable":
                    self._context.logger.warning("自主活动轮询失败：%s", exc)
            except Exception:
                self._context.logger.exception("自主活动轮询失败")

    def _tick(self):
        assistant = self._assistant()
        snapshot = assistant.activity_snapshot()
        if snapshot["state"] != "running":
            return
        with self._lock:
            due = self._store.due(self._clock())
        for wakeup_id in due:
            if self._stop.is_set():
                return
            with self._lock:
                row = self._store.pending(wakeup_id)
                if row:
                    self._deliver_wakeup(assistant, row, self._clock(), snapshot.get("last_outage"))
        with self._lock:
            if not self._stop.is_set():
                self._deliver_idle(assistant, self._clock())

    def _deliver_wakeup(self, assistant, row, now, outage):
        delay = max(0, now - row["due_at"])
        missed_while_stopped = outage and outage["stopped_at"] <= row["due_at"] <= outage["started_at"]
        delay_note = ""
        if missed_while_stopped:
            delay_note = f"（因停机延迟了约 {int(delay // 60)} 分钟）"
        elif delay >= 60:
            delay_note = f"（延迟约 {int(delay // 60)} 分钟）"
        result = assistant.enqueue_event({
            "id": row["id"], "channel": row["channel"], "peer": row["peer"], "time": now,
            "kind": "wakeup", "target": row["target"], "text": row["note"],
            "expired": delay > self._config["wakeupGraceSeconds"],
            "event": {"createdBy": row["created_by"], "createdAt": self._local_time(row["created_at"]),
                      "scheduledTime": self._local_time(row["due_at"]), "note": row["note"], "delayNote": delay_note},
        })
        if result.get("expired"):
            self._store.settle(row["id"], "expired")
        elif result.get("accepted") or result.get("duplicate"):
            self._store.settle(row["id"], "fired", result.get("eventTime", now))

    def _local_time(self, timestamp):
        moment = EPOCH + timedelta(seconds=timestamp)
        try:
            return moment.astimezone(self._zone).isoformat(timespec="seconds")
        except OverflowError:
            return moment.isoformat(timespec="seconds")

    def _idle_state(self, snapshot, now):
        owner_at = snapshot.get("last_owner_message_at")
        manual_at = self._store.get("manual_contact_at")
        contact = max((stamp for stamp in (owner_at, manual_at) if stamp is not None), default=None)
        cycle = self._store.get("idle_cycle", {})
        count = cycle.get("count", 0) if cycle.get("contact") == contact else 0
        last_idle = max((stamp for stamp in (self._store.get("last_idle_tick_at"), cycle.get("lastTickAt"))
                         if stamp is not None), default=None)
        last_dream = snapshot.get("last_dream_at")
        paused = self._store.get("paused", False)
        sleeping = (last_dream is not None and not snapshot.get("owner_waiting_at_wake")
                    and (contact is None or last_dream > contact))
        next_at = None
        if (self._config["idleEnabled"] and not paused and not sleeping and contact is not None
                and count < MAX_IDLE_TICKS and now < contact + IDLE_WINDOW_SECONDS):
            next_at = max(contact + self._config["firstIdleSeconds"],
                          last_idle + self._config["idleIntervalSeconds"] if last_idle is not None else contact)
            if next_at >= contact + IDLE_WINDOW_SECONDS:
                next_at = None
        return {"state": snapshot["state"], "paused": paused, "sleeping": sleeping, "idleEnabled": self._config["idleEnabled"],
                "lastContactAt": contact, "sinceContactSeconds": max(0, now - contact) if contact is not None else None,
                "lastIdleTickAt": last_idle, "nextIdleAt": next_at, "idleCount": count,
                "hasOrigin": bool(snapshot.get("last_owner_origin")),
                "pendingWakeups": self._store.pending_count(), "wakeupMaxPending": self._config["wakeupMaxPending"]}

    def review_window(self):
        # No cross-plugin lock while assistant holds its scheduling condition.
        if self._config["idleEnabled"]:
            first = self._config["firstIdleSeconds"]
            return first, first + 2*self._config["checkIntervalSeconds"]

    def _deliver_idle(self, assistant, now, *, manual=False):
        snapshot = assistant.activity_snapshot()
        state = self._idle_state(snapshot, now)
        origin = snapshot.get("last_owner_origin")
        deadline = state["nextIdleAt"]
        if not origin or snapshot["state"] != "running":
            return False
        if not manual and (deadline is None or now < deadline):
            return False
        attempt = state["idleCount"] + 1
        key = uuid4().hex if manual else f"{state['lastContactAt']}:auto:{attempt}"
        owner_at = snapshot.get("last_owner_message_at")
        minutes = int(max(0, now - owner_at) // 60) if owner_at is not None else None
        last_send = snapshot.get("last_outbound_at")
        outbound = snapshot.get("unreplied_outbound_count", 0)
        result = assistant.enqueue_event({
            **origin, "id": "idle-" + sha256(key.encode()).hexdigest(), "time": now,
            "kind": "idle_tick", "target": "think", "text": "",
            "ownerContactAt": owner_at, "lastDreamAt": snapshot.get("last_dream_at"),
            "event": {"now": self._local_time(now), "sinceOwnerContact": f"{minutes} 分钟" if minutes is not None else "未知",
                      "unrepliedCount": outbound,
                      "lastOutboundNote": f"（最近一次在 {self._local_time(last_send)}）" if outbound and last_send else ""},
        })
        if result.get("accepted") or result.get("duplicate"):
            tick_at = result.get("eventTime", now)
            if manual:
                self._store.set("last_idle_tick_at", tick_at)
            else:
                self._store.set("idle_cycle", {"contact": state["lastContactAt"], "count": attempt,
                                               "lastTickAt": tick_at})
            return True
        return False

    def status(self):
        with self._lock:
            try:
                snapshot = self._assistant().activity_snapshot()
            except PlatformError as exc:
                if exc.code != "service_unavailable":
                    raise
                snapshot = {"state": "not_started"}
            return self._idle_state(snapshot, self._clock())

    def mark_contact(self):
        with self._lock:
            self._store.set("manual_contact_at", self._clock())
            return self.status()

    def pause(self, value):
        with self._lock:
            self._store.set("paused", value)
            return self.status()

    def trigger_idle(self):
        with self._lock:
            if not self._deliver_idle(self._assistant(), self._clock(), manual=True):
                raise PlatformError("idle_not_available", "助手或思考对话正忙、尚未启动，或尚无主人 QQ 来信可用于路由", 409)
            return {"accepted": True}

    def _due_time(self, args, now):
        try:
            if "at" in args:
                value = args["at"]
                if not isinstance(value, str) or not DATE_TIME.fullmatch(value):
                    raise ValueError("at 需要带时区的日期和时刻，例如 2027-12-10T09:00:00+08:00")
                due = (datetime.fromisoformat(value) - EPOCH).total_seconds()
                iso_time(due)
            else:
                delay = args["delayMinutes"]
                if type(delay) not in (int, float) or not math.isfinite(delay):
                    raise ValueError("delayMinutes 需要有限的分钟数")
                due = now + delay * 60
                EPOCH + timedelta(seconds=due)
        except OverflowError as exc:
            raise ValueError("计划时间无法表示，请使用有效的日期和时刻") from exc
        if due - now < self._config["wakeupMinDelayMinutes"] * 60:
            raise ValueError(f"闹钟至少提前 {self._config['wakeupMinDelayMinutes']} 分钟设置")
        return due

    def wakeup_schedule(self, args, *, creator, session_id, origin, request_id):
        if (set(args) - {"note", "target", "at", "delayMinutes"} or ("at" in args) == ("delayMinutes" in args)):
            raise ValueError("创建闹钟时，at 和 delayMinutes 必须二选一")
        note, target = args.get("note"), args.get("target", creator)
        if not isinstance(note, str) or not note.strip() or len(note) > 500:
            raise ValueError("闹钟备忘需要 1—500 字的非空正文")
        note.encode("utf-8")
        if target not in KINDS:
            raise ValueError("闹钟只能唤醒 daily 或 think")
        if "delayMinutes" in args and (type(args["delayMinutes"]) not in (int, float)
                                        or (type(args["delayMinutes"]) is float and not math.isfinite(args["delayMinutes"]))):
            raise ValueError("delayMinutes 需要有限的分钟数")
        if "at" in args and not isinstance(args["at"], str):
            raise ValueError("at 需要带时区的日期和时刻")
        wakeup_id = "wakeup-" + sha256(request_id.encode()).hexdigest()
        payload = json.dumps({**args, "note": note.strip(), "target": target}, ensure_ascii=False, sort_keys=True)
        with self._lock:
            now = self._clock()
            return self._store.schedule(wakeup_id, creator, session_id, target, note.strip(), origin, now, payload,
                                        lambda: self._due_time(args, now), self._config)

    def wakeup_list(self, args):
        if set(args) - {"status", "limit", "offset"}:
            raise ValueError("闹钟列表只接受 status、limit、offset")
        status, limit, offset = args.get("status", "pending"), args.get("limit", 25), args.get("offset", 0)
        if status not in ("pending", "all") or type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset < 2**63 - 100:
            raise ValueError("列表需要 pending 或 all、1—100 的条数和有效分页偏移")
        with self._lock:
            return self._store.list(status, limit, offset)

    def _http_list(self, request):
        try:
            return self.wakeup_list({"status": request.args.get("status", "pending"),
                                     "limit": int(request.args.get("limit", 25)), "offset": int(request.args.get("offset", 0))})
        except ValueError as exc:
            raise PlatformError("invalid_wakeup_list", str(exc)) from exc

    def wakeup_cancel(self, args):
        wakeup_id = args.get("wakeupId")
        if set(args) != {"wakeupId"} or not isinstance(wakeup_id, str) or not WAKEUP_ID.fullmatch(wakeup_id):
            raise PlatformError("invalid_wakeup_id", "闹钟编号无效")
        with self._lock:
            return self._store.cancel(wakeup_id)
