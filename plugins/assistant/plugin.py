"""Assistant input, daily session, and maintenance on the Core plugin SDK."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
import re
import threading
from xixi_core.injections import DAILY_REVIEW, HANDOFF
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid

from xixi_core.config import DEFAULT as CORE_DEFAULTS
from xixi_core.platform.errors import PlatformError

from . import forwards
from .state import Store, message_record
from .work_events import EVENT_KINDS, WorkEvents


class _NoNtfyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# The transport distinguishes commands never written from lost receipts.
DEFINITE_SEND_FAILURES = {
    "onebot_disconnected", "onebot_rejected", "onebot_busy", "onebot_wrong_recipient", "service_unavailable",
}
MIN_DREAM_INTERVAL = 12 * 60 * 60
AUTONOMY_EVENTS = {"idle_tick", "wakeup"}
DREAM_INTERRUPT_TIMEOUT = 120
ENV_NAME_FIELDS = {"ntfyUrlEnv", "ntfyTokenEnv"}
DEFAULTS = {
    "startOnEnable": False,
    "startupUnreadPrompt": "以下是停机期间的消息。按原时间和后续消息判断哪些还需要处理，已经完成或叫停的不用重做。",
    "handoffPrompt": HANDOFF,
    "dreamPrompt": "现在开始本批睡前回顾。",
    "maxBatchMessages": 12,
    "maxBatchChars": 16000,
    "ownerDebounceSeconds": 1.2,
    "heartbeatSeconds": 15,
    "automaticHandoff": True,
    "handoffIdleSeconds": 1800,
    "handoffMinTurns": 50,
    "handoffContextRatio": 0.66,
    "thinkHandoffMinTurns": 40,
    "thinkHandoffContextRatio": 0.80,
    "automaticDream": True,
    "dreamIdleSeconds": 14400,
    "dreamIntervalSeconds": 72000,
    "dreamMaxMessages": 0,
    "ntfyUrlEnv": "XIXI_NTFY_URL",
    "ntfyTokenEnv": "XIXI_NTFY_TOKEN",
}

NUMERIC_LIMITS = {
    "maxBatchMessages": (1, 100),
    "maxBatchChars": (1, 1000000),
    "heartbeatSeconds": (1, 300),
    "handoffIdleSeconds": (1, 86400),
    "handoffMinTurns": (1, 10000),
    "thinkHandoffMinTurns": (1, 10000),
    "dreamIdleSeconds": (1, 604800),
    "dreamIntervalSeconds": (MIN_DREAM_INTERVAL, 604800),
    "dreamMaxMessages": (0, 100000),
}

FLOAT_LIMITS = {
    "ownerDebounceSeconds": (0.0, 30.0),
    "handoffContextRatio": (0.01, 1.0),
    "thinkHandoffContextRatio": (0.01, 1.0),
}


class Plugin:
    def __init__(self):
        self._condition = threading.Condition()
        self._send_lock = threading.Lock()
        self._delivery = None
        self._review = None
        self._daily_cancel = None
        self._prioritize_owner = False
        self._think_delivery = None
        self._think_active = False
        self._think_cancel = None
        self._think_stop_unconfirmed = False
        self._active_dream = None
        self._state = "not_started"
        self._activity = None
        self._requested = None
        self._pull = None
        self._pull_in_progress = False
        self._resume_on_start = False
        self._closing = False
        self._cancel = threading.Event()
        self._thread = None
        self._think_thread = None
        self._store = None
        self._work = None
        self._last_error = None
        self._last_archive_error = None
        self._last_ntfy_error = None
        self._no_dream_material = None
        self._handoff_note = ""
        self._usage_checked = None
        self._think_usage_checked = None
        self._owner_debounce_first = None
        self._owner_debounce_until = 0.0

    @staticmethod
    def validate_config(config):
        if not isinstance(config, dict) or set(config) - DEFAULTS.keys():
            raise ValueError("助手配置包含未知字段")
        for name, value in config.items():
            default = DEFAULTS[name]
            if isinstance(default, bool) and not isinstance(value, bool):
                raise ValueError(f"{name} 需要布尔值")
            if name in ENV_NAME_FIELDS:
                if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
                    raise ValueError(f"{name} 须为大写环境变量名")
                continue
            if isinstance(default, str):
                Plugin._validate_prompt(name, value)
            if name in NUMERIC_LIMITS:
                low, high = NUMERIC_LIMITS[name]
                if type(value) is not int or not low <= value <= high:
                    raise ValueError(f"{name} 需要 {low}—{high} 之间的整数")
            if name in FLOAT_LIMITS:
                low, high = FLOAT_LIMITS[name]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not low <= value <= high):
                    raise ValueError(f"{name} 需要 {low}—{high} 之间的数值")

    @staticmethod
    def _validate_prompt(name, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 10000:
            raise ValueError(f"{name} 需要 1—10000 字符的非空文本")
        text.encode("utf-8")

    def start(self, context):
        self.validate_config(context.config)
        self._context = context
        self._config = {**DEFAULTS, **context.config}
        self._store = Store(context.data_dir / "assistant.sqlite3")
        self._work = WorkEvents(context, self.enqueue_event, self._work_changed)
        self._work.start()
        context.services.provide("assistant", self)
        context.http.register("GET", "/status", lambda _request: self.status())
        context.http.register("POST", "/start", lambda _request: self.start_receiving())
        context.http.register("POST", "/stop", lambda _request: self.stop_receiving())
        context.http.register("POST", "/handoff", self._request_daily_handoff)
        context.http.register("POST", "/think-handoff", lambda _request: self._request_think_handoff())
        context.http.register("POST", "/dream", lambda _request: self._request_maintenance("dream"))
        context.http.register("POST", "/startup-unread", lambda _request: self._retry_pull())
        context.http.register("GET", "/startup-prompt", lambda _request: self._read_startup_prompt())
        context.http.register("PUT", "/startup-prompt", self._write_startup_prompt)
        context.http.register("GET", "/handoff-prompt", lambda _: {"text": self._handoff_prompt()})
        context.http.register("PUT", "/handoff-prompt", self._write_handoff_prompt)
        context.http.register("GET", "/tasks", lambda _request: {"items": self.list_tasks()})
        context.http.register("POST", "/system-events", lambda request: self.publish_system_event(request.get_json()))
        context.http.register("POST", "/skip-input", lambda request: self.skip_input(request.get_json()))
        self._resume_on_start = self._store.get("desired_running", self._config["startOnEnable"])
        self._thread = threading.Thread(target=self._run, name="xixi-assistant", daemon=True)
        self._thread.start()
        self._think_thread = threading.Thread(target=self._run_think, name="xixi-assistant-think", daemon=True)
        self._think_thread.start()

    def _service(self, name):
        return self._context.services.get(name)

    def _handoff_prompt(self):
        with self._condition:
            return self._store.get("handoff_prompt", self._config["handoffPrompt"])

    def _write_handoff_prompt(self, request):
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {"text"}:
            raise PlatformError("invalid_handoff_prompt", "请填写交接提示")
        self._validate_prompt("交接提示", body["text"])
        with self._condition:
            self._store.update(handoff_prompt=body["text"])
        return body

    def _read_startup_prompt(self):
        with self._condition:
            return {"text": self._store.get("startup_prompt", self._config["startupUnreadPrompt"])}

    def _write_startup_prompt(self, request):
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {"text"}:
            raise PlatformError("invalid_startup_prompt", "补收提示需要一个 text 字段")
        try:
            self._validate_prompt("补收提示", body["text"])
        except ValueError as exc:
            raise PlatformError("invalid_startup_prompt", str(exc)) from exc
        with self._condition:
            self._store.update(startup_prompt=body["text"])
        return body

    def status(self):
        with self._condition:
            return self._status()

    def activity_snapshot(self):
        with self._condition:
            owner_at = self._store.get("last_owner_message_at")
            count, last_outbound = self._store.unreplied_outbound(owner_at)
            return {"state": self._state, "activity": self._activity, "requested": self._requested,
                    "pull_in_progress": self._pull is not None, "think_running": self._think_active,
                    "think_queue_depth": self._store.queued_think(),
                    "last_dream_at": self._store.get("last_dream_at"),
                    "owner_waiting_at_wake": self._store.get("owner_waiting_at_wake", False),
                    "last_owner_message_at": owner_at, "last_owner_origin": self._store.get("last_owner_origin"),
                    "last_outage": self._store.get("last_outage"),
                    "unreplied_outbound_count": count, "last_outbound_at": last_outbound}

    def _status(self):
        last_dream_at = self._store.get("last_dream_at")
        gaps = self._store.get("history_gaps", [])
        retry = self._store.get("failed_window") or next(iter(gaps), None)
        return {
            "state": self._state,
            "activity": self._activity,
            "requested": ("startup_unread" if self._resume_on_start or (self._pull and not self._pull_in_progress)
                          else self._requested),
            "queue_depth": self._store.queued(),
            "delivery_counts": dict(self._store.db.execute("SELECT status,count(*) FROM deliveries GROUP BY status")),
            "last_attachment_warning": self._store.get("last_attachment_warning"),
            "last_delivery": self._store.get("last_delivery"),
            "background_work_running": self._work.busy(),
            "session_id": self._store.get("session_id"),
            "think_session_id": self._store.get("think_session_id"),
            "think_running": self._think_active,
            "think_queue_depth": self._store.queued_think(),
            "startup_unread": self._store.get("startup_unread"),
            "retry_window": retry,
            "history_gaps": gaps,
            "pending_windows": len(self._store.get("failed_windows", [])) or int(bool(self._store.get("failed_window"))),
            "startup_unread_retry_available": retry is not None,
            "last_error": self._last_error,
            "last_archive_error": self._last_archive_error,
            "last_ntfy_error": self._last_ntfy_error,
            "session_usage": self._store.get("session_usage"),
            "turns_since_handoff": self._store.get("turns_since_handoff", 0),
            "think_session_usage": self._store.get("think_session_usage"),
            "think_turns_since_handoff": self._store.get("think_turns_since_handoff", 0),
            "last_dream_at": last_dream_at,
            "next_dream_at": last_dream_at + MIN_DREAM_INTERVAL if last_dream_at is not None else None,
        }

    def start_receiving(self):
        with self._condition:
            if self._state == "stopping" or self._closing:
                raise PlatformError("assistant_stopping", "助手正在停机", 409)
            if self._state == "not_started":
                now = time.time()
                window, interrupted = self._store.begin(now)
                self._resume_on_start = False
                self._runtime = {"started_at": now, "last_alive_at": now, "stopped_at": None}
                self._last_activity_at = now
                self._pull = (window, False)
                self._state = "running"
                if interrupted:
                    self._context.logger.warning("标记 %s 条中断输入，已接纳且未开始的输入继续排队", interrupted)
                self._condition.notify_all()
            return self._status()

    def _begin_stop(self, *, save_preference):
        self._resume_on_start = False
        if self._state == "running":
            runtime = dict(self._runtime, stopped_at=time.time())
            values = {"runtime": runtime}
            if save_preference:
                values["desired_running"] = False
            self._store.update(**values)
            self._runtime = runtime
            self._work.set_running(False)
            self._state = "stopping" if self._activity is not None or self._think_active or self._work.busy() else "not_started"
            if self._pull is not None and not self._pull_in_progress:
                window, retry = self._pull
                self._store.finish_pull([], window, retry=retry, cancelled=True)
                self._pull = None
            self._requested = None
            self._handoff_note = ""
            self._prioritize_owner = False
            self._condition.notify_all()
        elif save_preference:
            self._store.update(desired_running=False)

    def stop_receiving(self):
        with self._condition:
            self._begin_stop(save_preference=True)
            return self._status()

    def stop(self):
        with self._condition:
            if self._store is None:
                return
            self._closing = True
            self._begin_stop(save_preference=False)
            self._condition.notify_all()
        if self._work is not None:
            self._work.stop()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                with self._condition:
                    self._cancel.set()
                    if self._daily_cancel is not None:
                        self._daily_cancel.set()
                    if self._think_cancel is not None:
                        self._think_cancel.set()
                self._thread.join(timeout=10)
            if self._thread.is_alive():
                raise RuntimeError("助手当前工作未结束，请等待操作结束或重启 Core")
        if self._think_thread is not None and self._think_thread.is_alive():
            with self._condition:
                self._cancel.set()
                if self._think_cancel is not None:
                    self._think_cancel.set()
            self._think_thread.join(timeout=10)
            if self._think_thread.is_alive():
                raise RuntimeError("思考对话尚未停止，请重启 Core")
        with self._condition:
            self._store.close()
            self._store = None

    def _work_changed(self):
        with self._condition:
            if self._state == "stopping" and self._activity is None and not self._think_active and not self._work.busy():
                self._state = "not_started"
            self._condition.notify_all()

    def submit_background_task(self, data, *, request_id, origin):
        with self._condition:
            self._require_running()
        return self._work.submit_background_task(data, request_id=request_id, origin=origin)

    def task_status(self, task_id):
        return self._work.task_status(task_id)

    def list_tasks(self, limit=50):
        return self._work.list_tasks(limit)

    def read_task_result(self, task_id, offset=0, limit=4096, artifact_offset=None):
        return self._work.read_task_result(task_id, offset, limit, artifact_offset)

    def cancel_task(self, task_id):
        return self._work.cancel_task(task_id)

    def write_task_artifact(self, session_id, args, request_id):
        return self._work.write_task_artifact(session_id, args, request_id)

    def read_task_artifact(self, args):
        return self._work.read_task_artifact(args)

    def publish_system_event(self, data):
        with self._condition:
            self._require_running()
        try:
            return self._work.publish_system_event(data)
        except ValueError as exc:
            raise PlatformError("invalid_system_event", str(exc)) from exc

    def enqueue_event(self, data):
        kind = data.get("kind")
        target = data.get("target")
        if kind not in EVENT_KINDS | AUTONOMY_EVENTS | {"task_result", "internal", "task_overdue"} or not isinstance(data.get("event"), dict):
            raise ValueError("未知的助手系统事件")
        message = message_record(data)
        message.update(source="task_result" if kind == "task_result" else "system", sender="system",
                       event={**data["event"], "eventType": kind})
        with self._condition:
            if self._store is None:
                raise PlatformError("assistant_not_running", "助手状态库尚未打开", 409)
            if kind in AUTONOMY_EVENTS:
                blocked = self._check_autonomy_event(data, message, target)
                if blocked is not None:
                    return blocked
            if target == "think":
                accepted = self._store.enqueue_think(message)
                if accepted and kind == "idle_tick":
                    self._schedule_review(data.get("ownerContactAt"))
            else:
                accepted = self._store.enqueue(message, hold=self._pull is not None)
            self._condition.notify_all()
        return {"accepted": accepted, "duplicate": not accepted}

    def _schedule_review(self, owner_at):
        session = self._store.get("session_id")
        if (session and owner_at and owner_at != self._store.get("reviewed_owner")
                and self._store.get("turns_since_handoff", 0) and not self._store.has_queued_owner()):
            self._review = (session, owner_at)

    def _review_daily(self, session):
        try:
            try:
                persona = self._service("persona")
            except PlatformError:
                persona = None
            prompt = persona.review_prompt() if persona else DAILY_REVIEW
            if prompt and not self._daily_cancel.is_set():
                self._execute(session, [], kind="review", prompt=prompt, context={}, cancel_event=self._daily_cancel)
        except Exception:
            if not self._daily_cancel.is_set():
                raise

    def _check_autonomy_event(self, data, message, target):
        kind = data["kind"]
        if target not in ("daily", "think") or kind == "idle_tick" and target != "think":
            raise ValueError("自主活动事件的目标会话无效")
        prior = self._store.autonomy_event_time(message, target)
        if prior is not None:
            return {"accepted": False, "duplicate": True, "eventTime": prior}
        if self._state != "running" or self._closing:
            return {"deferred": True}
        if data.get("expired"):
            return {"expired": True}
        if self._pull is not None or self._requested in {"dream", "handoff"} or self._activity in {"dream", "handoff"}:
            return {"deferred": True}
        if kind == "idle_tick" and (self._think_active or self._store.queued_think()
                or self._store.get("last_owner_message_at") != data.get("ownerContactAt")
                or self._store.get("last_owner_origin") != {key: message[key] for key in ("channel", "peer")}
                or self._store.get("last_dream_at") != data.get("lastDreamAt")
                or self._dream_due(time.time())):
            return {"deferred": True}
        return None

    def active_origin(self, kind, session, turn):
        with self._condition:
            delivery = self._think_delivery if kind == "think" else self._delivery
            if (not delivery or delivery[:2] != (session, turn) or self._cancel.is_set()
                    or (kind == "think" and self._think_cancel is not None and self._think_cancel.is_set())
                    or (kind == "daily" and self._daily_cancel is not None and self._daily_cancel.is_set())):
                raise PlatformError("assistant_turn_inactive", "调用已离开当前会话轮次", 409)
            return {key: delivery[3][key] for key in ("channel", "peer")}

    def message_session(self, kind, session, turn, request_id, text):
        if kind not in {"daily", "think"}:
            raise ValueError("只有常规会话和思考对话可以互相转达")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ValueError("内部消息需要 1—8000 字非空正文")
        origin = self.active_origin(kind, session, turn)
        target = "daily" if kind == "think" else "think"
        return self.enqueue_event({
            **origin, "id": "internal-" + sha256(request_id.encode()).hexdigest(),
            "kind": "internal", "target": target, "time": time.time(),
            "text": text, "event": {"from": kind, "sessionId": session},
        })

    def session_overview(self):
        with self._condition:
            return {"daily": self._store.get("session_id"), "think": self._store.get("think_session_id")}

    def _run_think(self):
        while True:
            with self._condition:
                if self._closing:
                    return
                message = self._store.claim_think() if (
                    self._state == "running" and self._activity != "dream" and not self._pull
                ) else None
                if message is None:
                    self._condition.wait()
                    continue
                self._think_active = True
                self._think_cancel = cancel = threading.Event()
                self._think_stop_unconfirmed = False
                session = self._store.get("think_session_id")
                generation = self._store.get("think_generation")
            status = "failed"
            dispatched = False
            stop_unconfirmed = False
            try:
                if session is None:
                    session = self._open_session(kind="think")
                turn = "input-" + uuid.uuid4().hex
                with self._condition:
                    if generation == self._store.get("think_generation"):
                        self._store.update(think_session_id=session)
                    self._think_delivery = (session, turn, 0, message)
                self._guard_cancel()
                if cancel.is_set():
                    raise PlatformError("dsh_interrupted_before_submit", "思考对话在提交前已中断", 409)
                dispatched = True
                self._execute(session, [message], kind="think", prompt="",
                              context={"_deliveryId": turn}, cancel_event=cancel)
                status = "completed"
            except Exception as exc:
                if cancel.is_set() and (not dispatched or isinstance(exc, PlatformError) and
                                         exc.code in {"dsh_interrupted", "dsh_interrupted_before_submit"}):
                    status = "interrupted"
                else:
                    stop_unconfirmed = cancel.is_set()
                    self._report_error("think", exc)
            finally:
                with self._send_lock, self._condition:
                    self._think_delivery = None
                    self._think_active = False
                    self._think_cancel = None
                    self._think_stop_unconfirmed = stop_unconfirmed
                    same_session = generation == self._store.get("think_generation")
                    self._store.finish_think(message["id"], status, count_input=dispatched and same_session)
                    latest_think = self._store.latest_think_settled()
                    self._work_changed()
                    self._condition.notify_all()
                if dispatched and same_session and not self._cancel.is_set() and not cancel.is_set():
                    self._refresh_think_session_usage(session, latest_think)

    def skip_input(self, data):
        if not isinstance(data, dict) or set(data) != {"channel", "peer", "id"}:
            raise PlatformError("invalid_input", "跳过需要渠道、会话对象和原消息编号")
        try:
            normalized = message_record(dict(data, time=0))
        except (ValueError, TypeError) as exc:
            raise PlatformError("invalid_input", str(exc)) from exc
        with self._condition:
            state = self._store.skip_input(normalized["channel"], normalized["peer"], normalized["id"])
            if state is None:
                raise PlatformError("input_not_found", "消息不存在", 404)
            if state != "skipped":
                raise PlatformError("input_cannot_skip", "仅能跳过已排队、失败或中断的主人消息", 409)
            self._condition.notify_all()
        return {"id": normalized["id"], "state": state}

    def receive(self, message):
        with self._condition:
            if self._resume_on_start:
                self.start_receiving()
            self._require_running()
            try:
                message = message_record(message)
            except (ValueError, TypeError, OverflowError) as exc:
                raise PlatformError("invalid_message", str(exc)) from exc
            received_at = time.time()
            accepted = self._store.enqueue(message, hold=self._pull is not None, owner_received_at=received_at)
            if accepted:
                self._review = None
                if self._activity == "review" and self._daily_cancel:
                    self._daily_cancel.set()
                if self._daily_cancel is not None:
                    self._prioritize_owner = True
                debounce = float(self._config["ownerDebounceSeconds"])
                if debounce > 0 and self._pull is None:
                    now_mono = time.monotonic()
                    if self._owner_debounce_first is None:
                        self._owner_debounce_first = now_mono
                    max_wait = min(30.0, max(debounce * 4.0, debounce))
                    self._owner_debounce_until = min(now_mono + debounce, self._owner_debounce_first + max_wait)
                self._last_activity_at = received_at
                self._heartbeat(self._last_activity_at)
                self._condition.notify_all()
            return {"accepted": accepted, "duplicate": not accepted}

    def _require_running(self):
        if self._state != "running" or self._closing:
            raise PlatformError("assistant_not_running", "助手未接收渠道消息或启动新工作", 409)

    def _request_daily_handoff(self, request):
        body = request.get_json() if request is not None and request.content_length else {}
        if not isinstance(body, dict) or not isinstance(body.get("note", ""), str):
            raise PlatformError("invalid_handoff_note", "留言应为文本")
        return self._request_maintenance("handoff", note=body.get("note", "").strip())

    def _request_maintenance(self, kind, *, note=""):
        with self._condition:
            self._require_running()
            if self._pull or self._pull_in_progress or self._requested or self._activity in {"dream", "handoff"}:
                raise PlatformError("assistant_busy", "助手已有整理或补收工作", 409)
            if kind == "handoff" and self._store.get("session_id") is None:
                raise PlatformError("assistant_no_session", "当前还没有会话可整理", 409)
            library = self._maintenance_library()
            if kind == "dream":
                last = self._store.get("last_dream_at")
                if last is not None and time.time() - last < MIN_DREAM_INTERVAL:
                    raise PlatformError("dream_interval", "两次做梦至少间隔 12 小时", 409)
                if not self._dream_material(library, automatic=False):
                    raise PlatformError("dream_no_dialogue", "当前没有待整理的已处理对话", 409)
            self._requested = kind
            self._handoff_note = note
            self._condition.notify_all()
            return self._status()

    def _request_think_handoff(self):
        with self._condition:
            self._require_running()
            if self._think_active or self._store.queued_think():
                raise PlatformError("assistant_think_busy", "思考对话正在处理或有排队消息，请等处理完成后换聊", 409)
            if self._store.get("think_session_id") is None:
                raise PlatformError("assistant_no_think_session", "当前还没有思考会话", 409)
            self._think_handoff(self._store.latest_think_settled(), reason="manual")
            return self._status()

    def channel_link(self, connected, at):
        # Called on the socket reader. Only schedule work here; history needs this reader for replies.
        with self._condition:
            if self._store is None:
                return
            gap = self._store.get("channel_gap")
            if not connected:
                if self._state == "running" and gap is None:
                    self._store.update(channel_gap=at - self._config["heartbeatSeconds"])
                return
            if gap is None:
                return
            window = {"stopped_at": gap, "started_at": at, "estimated": True,
                      "duration_seconds": max(0, at-gap), "reconnect": True}
            pending = self._store.get("reconnect_windows", [])
            self._store.update(channel_gap=None, reconnect_windows=pending + [window])
            self._schedule_reconnect()
            self._condition.notify_all()

    def _schedule_reconnect(self):
        pending = self._store.get("reconnect_windows", [])
        if pending and self._state == "running" and self._pull is None:
            self._pull = (pending[0], False)
            self._work.set_running(False)

    def _retry_pull(self):
        with self._condition:
            self._require_running()
            if self._pull or self._pull_in_progress or self._requested or self._activity:
                raise PlatformError("assistant_busy", "请等待当前工作结束再补收", 409)
            window = self._store.get("failed_window") or next(iter(self._store.get("history_gaps", [])), None)
            if window is None:
                raise PlatformError("no_failed_unread", "当前没有可重试的启动补收", 409)
            self._store.update(startup_unread={"state": "pulling", "count": 0, "window": window})
            self._pull = (window, True)
            self._work.set_running(False)
            self._condition.notify_all()
            return self._status()

    def _heartbeat(self, now):
        if now - self._runtime["last_alive_at"] >= self._config["heartbeatSeconds"]:
            self._runtime = dict(self._runtime, last_alive_at=now)
            self._store.update(runtime=self._runtime)

    def _maintenance_library(self):
        try:
            return self._service("library")
        except PlatformError as exc:
            if exc.code == "service_unavailable":
                raise PlatformError("maintenance_library_unavailable", "图书馆暂缓，换聊与做梦暂缓，普通消息可继续处理", 409) from exc
            raise

    def _restore_reply_dates(self, library):
        recovered = []
        for row in self._store.missing_reply_dates():
            try:
                record = library.archived_message(row["reply_ref"])
                sent_at = datetime.fromisoformat(record["sentAt"]).timestamp()
            except (ValueError, KeyError):
                continue
            recovered.append((sent_at, row["order_no"]))
        if recovered:
            self._store.save_reply_dates(recovered)

    def _dream_material(self, library, *, automatic):
        zone = library.timezone
        today = datetime.now(zone).date()
        signature = (str(zone), today, self._store.latest_settled(), self._store.db.total_changes)
        if automatic and self._no_dream_material == signature:
            return None
        self._restore_reply_dates(library)
        candidate = self._store.dream_material(zone, self._config["dreamMaxMessages"], automatic=automatic)
        if candidate is None:
            if automatic:
                self._no_dream_material = signature
            return None
        self._no_dream_material = None
        return (zone, *candidate)

    def _owner_idle(self, now):
        owner_at = self._store.get("last_owner_message_at")
        if owner_at is None:
            return None
        return max(0.0, now - owner_at)

    def _dream_due(self, now, library=None):
        idle = self._owner_idle(now)
        last_dream = self._store.get("last_dream_at")
        if (not self._config["automaticDream"] or idle is None or idle < self._config["dreamIdleSeconds"]
                or (last_dream is not None and now - last_dream < self._config["dreamIntervalSeconds"])):
            return None
        if library is None:
            try:
                library = self._maintenance_library()
            except PlatformError:
                return None
        return self._dream_material(library, automatic=True)

    def _automatic_work(self, now):
        idle = self._owner_idle(now)
        if idle is None:
            return None, None
        latest = self._store.latest_settled()
        try:
            library = self._maintenance_library()
        except PlatformError:
            return None, None
        material = self._dream_due(now, library)
        if material:
            return "dream", material
        session_id = self._store.get("session_id")
        if (self._config["automaticHandoff"] and session_id is not None
                and idle >= self._config["handoffIdleSeconds"]
                and latest > self._store.get("handoff_attempt_order", 0)):
            turns_ready = self._store.get("turns_since_handoff", 0) >= self._config["handoffMinTurns"]
            usage = self._store.get("session_usage")
            fresh = (isinstance(usage, dict) and usage.get("session_id") == session_id
                     and usage.get("order") == latest)
            ratio = usage.get("ratio") if fresh else None
            ratio_ready = (isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
                           and math.isfinite(ratio) and ratio >= self._config["handoffContextRatio"])
            if turns_ready or ratio_ready:
                if self._store.get("reviewed_owner") != self._store.get("last_owner_message_at"):
                    try:
                        grace = self._service("autonomy").review_window()
                    except (PlatformError, AttributeError):
                        grace = None
                    if grace and grace[0] <= idle < grace[1]:
                        return None, None
                return "handoff", None
            if self._usage_checked != (session_id, latest):
                return "probe_usage", (session_id, latest)
        think_session_id = self._store.get("think_session_id")
        latest_think = self._store.latest_think_settled()
        if (self._config["automaticHandoff"] and think_session_id is not None
                and idle >= self._config["handoffIdleSeconds"]
                and not self._think_active and not self._store.queued_think()
                and latest_think > self._store.get("think_handoff_attempt_seq", 0)):
            think_turns_ready = self._store.get("think_turns_since_handoff", 0) >= self._config["thinkHandoffMinTurns"]
            think_usage = self._store.get("think_session_usage")
            think_fresh = (isinstance(think_usage, dict) and think_usage.get("session_id") == think_session_id
                           and think_usage.get("seq") == latest_think)
            think_ratio = think_usage.get("ratio") if think_fresh else None
            think_ratio_ready = (isinstance(think_ratio, (int, float)) and not isinstance(think_ratio, bool)
                                 and math.isfinite(think_ratio) and think_ratio >= self._config["thinkHandoffContextRatio"])
            if think_turns_ready or think_ratio_ready:
                return "think_handoff", latest_think
            if self._think_usage_checked != (think_session_id, latest_think):
                return "probe_think_usage", (think_session_id, latest_think)
        return None, None

    def _owner_debounce_remaining(self):
        if self._owner_debounce_until <= 0.0:
            return 0.0
        remaining = self._owner_debounce_until - time.monotonic()
        if remaining <= 0.0:
            self._reset_owner_debounce()
            return 0.0
        return remaining

    def _reset_owner_debounce(self):
        self._owner_debounce_first = None
        self._owner_debounce_until = 0.0

    def _next_work(self):
        if self._state != "running":
            return None, None
        now = time.time()
        self._heartbeat(now)
        if self._pull:
            return "startup_unread", self._pull
        if self._prioritize_owner and not self._store.has_queued_owner():
            self._prioritize_owner = False
            self._reset_owner_debounce()
        if self._prioritize_owner:
            remaining = self._owner_debounce_remaining()
            if remaining > 0:
                return "debounce_wait", remaining
            self._prioritize_owner = False
            self._reset_owner_debounce()
            batch = self._store.claim_batch(self._config, owner_first=True)
            if batch is not None:
                return ("chat" if not batch[2] else "startup_unread"), batch
        kind = self._requested
        manual = kind == "dream"
        self._requested = None
        note, self._handoff_note = self._handoff_note, ""
        material = None
        if kind is None:
            if self._store.has_queued_owner():
                remaining = self._owner_debounce_remaining()
                if remaining > 0:
                    return "debounce_wait", remaining
                self._reset_owner_debounce()
                batch = self._store.claim_batch(self._config, owner_first=True)
                if batch is None:
                    return None, None
                return ("chat" if not batch[2] else "startup_unread"), batch
            dream_material = self._dream_due(now)
            if dream_material:
                kind, material = "dream", dream_material
            elif self._review:
                session, owner_at = self._review
                self._review = None
                if session == self._store.get("session_id") and owner_at == self._store.get("last_owner_message_at"):
                    self._store.update(reviewed_owner=owner_at)
                    return "review", session
                return None, None
            elif self._store.queued():
                batch = self._store.claim_batch(self._config)
                if batch is None:
                    return None, None
                return ("chat" if not batch[2] else "startup_unread"), batch
            else:
                kind, material = self._automatic_work(now)
        if kind == "think_handoff":
            self._think_handoff(material)
            return None, None
        if kind in {"probe_usage", "probe_think_usage"}:
            return kind, material
        if kind == "handoff":
            self._store.update(handoff_attempt_order=self._store.latest_settled())
        if kind == "dream":
            if material is None:
                try:
                    material = self._dream_material(self._maintenance_library(), automatic=False)
                except PlatformError as exc:
                    return "dream", exc
            if not material:
                return None, None
            zone, day, end, _ = material
            self._store.start_dream(zone, day, end)
            return kind, (*material, None if manual else self._store.get("last_owner_message_at"))
        return kind, note if kind == "handoff" else None

    def _run(self):
        while True:
            with self._condition:
                if self._closing:
                    return
                if self._resume_on_start:
                    # The host opens this plugin's service gate only after start() returns.
                    try:
                        self._service("assistant")
                    except PlatformError:
                        self._condition.wait(timeout=0.01)
                        continue
                    self.start_receiving()
                try:
                    kind, data = self._next_work()
                except Exception as exc:
                    self._report_error("schedule", exc)
                    self._condition.wait(timeout=1)
                    continue
                if kind is None:
                    self._condition.wait(timeout=1 if self._state == "running" else None)
                    continue
                if kind == "debounce_wait":
                    self._condition.wait(timeout=min(1.0, max(0.01, data)))
                    continue
                if kind in {"probe_usage", "probe_think_usage"}:
                    probe = (kind, data)
                else:
                    probe = None
                    self._activity = kind
                    pulling = self._pull is not None
                    self._pull_in_progress = pulling
                    if not pulling and kind in {"chat", "startup_unread", "review"}:
                        self._daily_cancel = threading.Event()
            if probe is not None:
                probe_kind, probe_data = probe
                if probe_kind == "probe_think_usage":
                    self._refresh_think_session_usage(*probe_data)
                else:
                    self._refresh_session_usage(*probe_data)
                continue
            try:
                if pulling:
                    self._pull_unread(*data)
                elif kind == "review":
                    self._review_daily(data)
                elif kind == "handoff":
                    self._handoff(data)
                elif kind == "dream":
                    if isinstance(data, BaseException):
                        raise data
                    self._dream(*data)
                else:
                    self._chat(kind, *data)
            except Exception as exc:
                message_text = self._report_error(kind, exc)
                if kind == "dream":
                    self._notify_dream_failure(message_text, data)
            finally:
                with self._condition:
                    if kind == "dream":
                        self._work.resume_after_dream()
                    if pulling and self._pull is data:
                        self._pull = None
                    self._pull_in_progress = False
                    self._daily_cancel = None
                    self._activity = None
                    self._work_changed()
                    self._condition.notify_all()

    def _refresh_session_usage(self, session, order):
        usage_record = None
        try:
            bridge = self._service("dsh_bridge")
            getter = getattr(bridge, "session_usage", None)
            if callable(getter):
                usage = getter(session)
                if isinstance(usage, dict):
                    used, window = usage.get("usedTokens"), usage.get("contextWindow")
                    ratio = usage.get("ratio")
                    if ratio is None and (isinstance(used, (int, float)) and not isinstance(used, bool)
                                          and math.isfinite(used) and used >= 0
                                          and isinstance(window, (int, float)) and not isinstance(window, bool)
                                          and math.isfinite(window) and window > 0):
                        ratio = used / window
                    if isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and math.isfinite(ratio):
                        usage_record = {"session_id": session, "order": order, "ratio": ratio,
                                        "usedTokens": used, "contextWindow": window, "measuredAt": time.time()}
        except Exception as exc:
            self._context.logger.debug("获取会话用量失败：%s", exc)
        with self._condition:
            self._usage_checked = (session, order)
            if self._store is not None and self._store.get("session_id") == session:
                self._store.update(session_usage=usage_record)

    def _refresh_think_session_usage(self, session, seq):
        usage_record = None
        try:
            bridge = self._service("dsh_bridge")
            getter = getattr(bridge, "session_usage", None)
            if callable(getter):
                usage = getter(session)
                if isinstance(usage, dict):
                    used, window = usage.get("usedTokens"), usage.get("contextWindow")
                    ratio = usage.get("ratio")
                    if (isinstance(used, int) and not isinstance(used, bool) and used >= 0
                            and isinstance(window, int) and not isinstance(window, bool) and window > 0
                            and isinstance(ratio, (int, float)) and not isinstance(ratio, bool) and math.isfinite(ratio)):
                        usage_record = {
                            "session_id": session, "seq": seq,
                            "used_tokens": used, "context_window": window,
                            "ratio": float(ratio), "measured_at": time.time(),
                        }
        except Exception:
            usage_record = None
        with self._condition:
            self._think_usage_checked = (session, seq)
            if self._store is not None and self._store.get("think_session_id") == session:
                self._store.update(think_session_usage=usage_record)

    def _think_handoff(self, latest_seq, *, reason="auto"):
        # The scheduler and manual action hold _condition across the check and reset.
        previous = self._store.get("think_session_id")
        self._think_usage_checked = None
        self._store.update(
            think_session_id=None,
            think_generation=uuid.uuid4().hex,
            think_turns_since_handoff=0,
            think_session_usage=None,
            think_handoff_attempt_seq=latest_seq,
        )
        if self._context is not None:
            label = "手动" if reason == "manual" else "自动"
            self._context.logger.info("%s思考换聊已重置思考会话（原会话 %s），下次唤醒时新建", label, previous or "无")

    def _post_ntfy(self, title, text):
        url = os.environ.get(self._config["ntfyUrlEnv"], "").strip()
        if not url:
            return False
        token = os.environ.get(self._config["ntfyTokenEnv"], "").strip()
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError("ntfy 地址须为不含查询凭据的 HTTP(S) 地址")
        if token and parsed.scheme != "https":
            raise ValueError("携带 ntfy 令牌的通知必须使用 HTTPS")
        headers = {"Content-Type": "text/plain; charset=utf-8", "Title": title,
                   "Priority": "high", "Tags": "warning"}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(url, data=text.encode("utf-8"), headers=headers, method="POST")
        opener = urllib.request.build_opener(_NoNtfyRedirect())
        with opener.open(req, timeout=5):
            pass  # HTTP acceptance is enough. Reading the body can obscure a successful send.
        return True

    def _notify_dream_failure(self, error_text, data=None):
        lines = ["助手做梦失败"]
        if isinstance(data, tuple) and len(data) == 5:
            zone, day, _, refs, _ = data
            lines.append(f"日期：{day}（{len(refs)} 条归档原话）")
            lines.append(f"时间：{datetime.now(zone).strftime('%Y-%m-%d %H:%M:%S %Z')}")
        else:
            lines.append(f"时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
        lines.append(f"原因：{error_text}")
        try:
            if not self._post_ntfy("XiaoxiCore Dream Failed", "\n".join(lines)):
                return
            with self._condition:
                self._last_ntfy_error = None
        except Exception as exc:
            self._record_ntfy_error("做梦失败告警", exc)

    def _record_ntfy_error(self, event, exc):
        detail = str(exc)[:300] if isinstance(exc, ValueError) else type(exc).__name__
        if isinstance(exc, urllib.error.HTTPError):
            detail = f"HTTP {exc.code}"
        info = {"operation": "ntfy", "message": detail, "at": time.time()}
        with self._condition:
            self._last_ntfy_error = info
        self._context.logger.warning("%s ntfy 发送失败：%s", event, detail)

    def send_emergency_notification(self, session, turn, session_kind, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 400:
            raise ValueError("应急通知正文需要 1 到 400 字")
        with self._condition:
            if self._closing or self._cancel.is_set():
                raise PlatformError("assistant_stopping", "助手正在停止", 409)
            if session_kind == "daily":
                if not self._delivery or self._delivery[:2] != (session, turn):
                    raise PlatformError("notification_inactive", "应急通知需要正在运行的日常轮次", 409)
            elif session_kind == "think":
                if not self._think_delivery or self._think_delivery[:2] != (session, turn):
                    raise PlatformError("notification_inactive", "应急通知需要正在运行的思考轮次", 409)
            elif session_kind == "work":
                self._work.require_active_session(session)
            else:
                raise PlatformError("notification_inactive", "应急通知仅面向日常会话、思考对话和独立工作", 403)
            if not os.environ.get(self._config["ntfyUrlEnv"], "").strip():
                return {"status": "unconfigured", "message": "Core 尚未配置 ntfy"}
            prior = self._store.reserve_emergency(session, turn, time.time(),
                                                   think_body=text.strip() if session_kind == "think" else None)
            if prior is not None:
                return {"status": prior, "duplicate": True, "message": "本轮已有通知尝试，请勿重复发送"}
        try:
            status = "accepted" if self._post_ntfy("XiaoxiCore Emergency", text.strip()) else "unconfigured"
        except Exception as exc:
            # A timeout or other uncertain result must not be retried by the model.
            status = "failed" if isinstance(exc, (ValueError, urllib.error.HTTPError)) else "unknown"
            self._record_ntfy_error("DSH 应急通知", exc)
        else:
            with self._condition:
                self._last_ntfy_error = None
        with self._condition:
            self._store.finish_emergency(session, turn, status)
        self._context.logger.info("DSH 应急通知（%s）", status)
        return {"status": status}

    def _report_error(self, operation, error, *, archive=False):
        info = {"operation": operation, "message": f"{type(error).__name__}: {str(error)[:500]}", "at": time.time()}
        with self._condition:
            if archive:
                self._last_archive_error = info
            else:
                self._last_error = info
        self._context.logger.warning("%s 失败：%s", operation, info["message"])
        return info["message"]

    def _pull_unread(self, window, retry):
        messages, error, failures, gaps = [], None, {}, []
        # Repair settled inputs and confirmed replies without replaying channel operations.
        with self._condition:
            pending = self._store.pending_archives()
        for order, message in pending:
            if self._cancel.is_set():
                break
            repaired = self._archive([order], [message], repair=True)
            if repaired is None:
                break  # Library stopped or reloaded. Leave this and subsequent orders pending.
            refs = repaired.get(order)
            with self._condition:
                self._store.finish_archive_repair(order, refs[0] if refs else None)
        try:
            result = self._service("message_bridge").pull_unread(
                window["stopped_at"], window["started_at"], cancel_event=self._cancel,
                **({"account_starts": window["account_starts"], "default_start": window["default_start"]}
                   if window.get("account_starts") else {}),
                **({"retry_gap": True} if window.get("history_gap") else {}),
                **({"accounts": window["accounts"]} if window.get("accounts") else {}),
            )
            if isinstance(result, dict) and (result.get("failures") or result.get("gaps")):
                gaps = result.get("gaps", [])
                failures = result.get("failures", {})
                if failures:
                    error = self._report_error("startup_unread", RuntimeError("；".join(
                        f"账号尾号 {oid[-4:]} {reason}" for oid, reason in failures.items())))
                result = result["messages"]
            if not isinstance(result, list):
                raise ValueError("消息桥没有返回完整的未读消息列表")
            if window["stopped_at"] is None and result:
                raise ValueError("首次启动缺少停机边界，消息桥不能返回历史来信")
            recovered = [message_record(item) for item in result]
            if recovered:
                first, last = math.floor(window["stopped_at"]), math.floor(window["started_at"])
                if any(not first <= math.floor(message["time"]) <= last for message in recovered):
                    raise ValueError("消息桥返回了停机窗口之外的来信")
            messages = sorted(recovered, key=lambda message: message["time"])
        except Exception as exc:
            gaps = []
            failures = {}  # malformed results prove coverage for no account
            error = self._report_error("startup_unread", exc)
        with self._condition:
            cancelled = self._cancel.is_set()
            if cancelled:
                error = error or "助手工作因插件停止而中断"
            self._store.finish_pull([] if cancelled else messages, window, retry=retry, error=error, cancelled=cancelled, failures=failures, gaps=gaps)
            # Release and admit realtime under the same lock as queue promotion.
            self._pull = None
            pending = self._store.get("reconnect_windows", [])
            if pending and pending[0] == window:
                self._store.update(reconnect_windows=pending[1:])
            self._schedule_reconnect()
            if self._pull is None and self._state == "running" and not self._closing:
                self._work.set_running(True)

    def _guard_cancel(self):
        if self._cancel.is_set():
            raise RuntimeError("助手工作因插件停止而中断")

    def _open_session(self, existing=None, *, kind="daily", context=None):
        self._guard_cancel()
        bridge = self._service("dsh_bridge")
        session = bridge.open_session(kind=kind, context=context) if existing is None else bridge.open_session(existing)
        if not isinstance(session, str) or not session.strip():
            raise RuntimeError("DSH 未返回有效会话编号")
        if existing is not None and existing != session:
            raise RuntimeError("DSH 未能打开当前会话")
        return session

    def _current_session(self):
        with self._condition:
            current = self._store.get("session_id")
        session = self._open_session(current)
        if current is None:
            with self._condition:
                self._store.update(session_id=session)
        return session

    def _execute(self, session, messages, *, kind, prompt, context, cancel_event=None):
        self._guard_cancel()
        result = self._service("dsh_bridge").execute(
            session, messages, kind=kind, prompt=prompt, context=context, cancel_event=cancel_event or self._cancel,
        )
        if not isinstance(result, str):
            raise RuntimeError("DSH 未返回有效文本")
        if kind not in {"chat", "startup_unread", "think", "review"} and not result.strip():
            raise RuntimeError("DSH 未返回最终文本")
        return result

    def attachment_warning(self, warning):
        with self._condition:
            self._store.update(last_attachment_warning={"message": warning[:500], "at": time.time()})

    def mark_no_reply(self, session, turn):
        with self._condition:
            self.active_origin("daily", session, turn)
            if self._delivery[3].get("source", "owner") != "owner":
                raise ValueError("仅主人来信可以标记无需回复")
            self._store.update(last_no_reply_turn=turn)
            return {"status": "no_reply"}

    def send_outbound(self, session, turn, request, origin, text, *, kind="daily"):
        if not isinstance(text, str) or not text.strip() or len(text) > 1000000 or not isinstance(origin, dict):
            raise ValueError("发送需要有效正文和本轮来源")
        with self._send_lock:
            with self._condition:
                old = self._store.db.execute("SELECT * FROM deliveries WHERE request_id=?", (request,)).fetchone()
                if old:
                    if (old["session_id"], old["input_id"], old["body"], old["channel"], old["peer"]) != (
                            session, turn, text, origin.get("channel"), origin.get("peer")):
                        raise ValueError("同一发送编号对应了不同内容或目标")
                    if old["status"] == "sent":
                        return {"status": "sent", "receipt": {"id": old["receipt"]}}
                    return {"status": old["status"], "error": old["error"] or "发送结果待核实，请勿重发"}
                actual_origin = self.active_origin(kind, session, turn)
                _, _, order, message = self._think_delivery if kind == "think" else self._delivery
                if message.get("event", {}).get("eventType") == "idle_tick":
                    raise ValueError("摸鱼时请用 message_daily 把联系意图交给常规会话")
                if any(origin.get(key) != value for key, value in actual_origin.items()):
                    raise ValueError("发送目标与本轮消息不符")
                if any(
                    d["status"] in ("sending", "unknown")
                    and not (isinstance(d.get("body"), str) and d["body"].startswith(("[发送图片: ", "[发送文件: ", "[发送文件包: ")))
                    for d in self._store.deliveries(order, turn)
                ):
                    return {"status": "unknown", "error": "本轮已有发送结果待核实，请勿重发"}
                self._store.reserve_delivery(request, turn, session, order, message, text)
            try:
                receipt = self._service("message_bridge").send(message, text)
                if not isinstance(receipt, dict) or not receipt.get("id"):
                    raise PlatformError("onebot_invalid_receipt", "缺少渠道回执", 502)
            except Exception as exc:
                code = getattr(exc, "code", type(exc).__name__)
                definite = code in DEFINITE_SEND_FAILURES or code == "empty_reply"
                state = "failed" if definite else "unknown"
                error = ("发送失败" if definite else "发送结果待核实，勿重发") + f"（{code}）"
                with self._condition:
                    self._store.settle_delivery(request, state, error=error)
                return {"status": state, "error": error}
            with self._condition:
                self._store.settle_delivery(request, "sent", str(receipt["id"]), time.time())
            return {"status": "sent", "receipt": receipt}

    def send_outbound_media(self, session, turn, request, origin, media_kind, *,
                            path=None, paths=None, bundle_name=None, kind="daily"):
        if media_kind not in {"image", "file"}:
            raise ValueError("不支持的媒体发送类型")
        if kind not in {"daily", "think", "work"}:
            raise PlatformError("send_media_forbidden", "当前会话不能发送图片或文件", 403)
        bridge = self._service("message_bridge")
        if media_kind == "image":
            if not isinstance(path, str) or not path.strip():
                raise ValueError("发送图片需要提供 path")
            validated = bridge.validate_image(path)
            summary = f"[发送图片: {validated['displayName']}]"
        else:
            if not isinstance(paths, list) or not paths:
                raise ValueError("发送文件需要提供至少一个路径的 paths 列表")
            validated = bridge.validate_files(paths, bundle_name=bundle_name)
            if validated["bundled"]:
                summary = f"[发送文件包: {validated['displayName']}（共 {validated['fileCount']} 个文件）]"
            else:
                summary = f"[发送文件: {validated['displayName']}]"
        with self._send_lock:
            with self._condition:
                old = self._store.db.execute("SELECT * FROM deliveries WHERE request_id=?", (request,)).fetchone()
                if old:
                    if (old["session_id"], old["input_id"], old["body"]) != (session, turn, summary):
                        raise ValueError("同一发送编号对应了不同内容或目标")
                    if old["status"] == "sent":
                        return {"status": "sent", "receipt": {"id": old["receipt"]}}
                    return {"status": old["status"], "error": old["error"] or "发送结果待核实，请勿重发"}
                if kind == "work":
                    actual_origin = self._work.active_origin(session)
                    order = 0
                    message = dict(actual_origin)
                else:
                    if not isinstance(origin, dict):
                        raise ValueError("发送需要本轮来源")
                    actual_origin = self.active_origin(kind, session, turn)
                    _, _, order, message = self._think_delivery if kind == "think" else self._delivery
                    if message.get("event", {}).get("eventType") == "idle_tick":
                        raise ValueError("摸鱼时请用 message_daily 把联系意图交给常规会话")
                    if any(origin.get(key) != value for key, value in actual_origin.items()):
                        raise ValueError("发送目标与本轮消息不符")
                if any(d["status"] in ("sending", "unknown") for d in self._store.deliveries(order, turn)):
                    return {"status": "unknown", "error": "本轮已有发送结果待核实，请勿重发"}
                self._store.reserve_delivery(request, turn, session, order, message, summary)
            try:
                if media_kind == "image":
                    receipt = bridge.send_image(message, path, validated=validated)
                else:
                    receipt = bridge.send_file(message, paths, bundle_name=bundle_name, validated=validated)
                if not isinstance(receipt, dict) or not receipt.get("id"):
                    raise PlatformError("onebot_invalid_receipt", "缺少渠道回执", 502)
            except Exception as exc:
                code = getattr(exc, "code", type(exc).__name__)
                definite = code in DEFINITE_SEND_FAILURES or code == "ValueError"
                state = "failed" if definite else "unknown"
                detail = str(exc)[:200] if isinstance(exc, ValueError) else code
                error = ("发送失败" if definite else "已尝试发送，未拿到回执，可请主人确认，勿重发") + f"（{detail}）"
                with self._condition:
                    self._store.settle_delivery(request, state, error=error)
                return {"status": state, "error": error}
            with self._condition:
                self._store.settle_delivery(request, "sent", str(receipt["id"]), time.time())
            return {"status": "sent", "receipt": receipt}

    def _present_private(self, row, cancel):
        if any(isinstance(a, dict) and a.get("type") == "forward" for a in row.get("attachments", [])):
            row = forwards.prepare(row, self._service("message_bridge"), self._context.data_dir / "forwards", cancel)
        reply = row.get("replyTo")
        if not (row.get("channel", "").startswith("onebot:") and isinstance(reply, dict) and reply.get("messageId")):
            return row
        target = str(reply["messageId"])
        name, text = "", ""
        try:
            quote = self._service("message_bridge").quoted_message(row, target, cancel)
            if quote:
                name, parts = quote
                if isinstance(parts, list):
                    parts = [part for part in parts if part.get("type") != "reply"]
                text = forwards.render_node({"message": parts})
        except Exception:
            # A missing or expired QQ reference must not interrupt the current turn.
            pass
        if not text:
            with self._condition:
                local = self._store.local_quote(row["channel"], row["peer"], target)
            if local:
                name, text = name or local[0], local[1]
        text = text or reply.get("text") or "【未取得原文】"
        body = f"【引用消息】\n【发件人】{name or '未知'}\n【引用正文】{text}\n【本轮正文】{row['text']}"
        shown = dict(row, text=body, attachments=[a for a in row.get("attachments", [])
                                                  if not isinstance(a, dict) or a.get("type") != "reply"])
        shown.pop("replyTo", None)
        return shown

    def _chat(self, kind, orders, messages, context):
        executed = False
        session = None
        recovery_orders = []
        synced = []
        steered = []
        uncertain = []
        status = "failed"
        cancel = self._daily_cancel
        turn = None
        reply_order = orders[-1]
        origin = (messages[-1]["channel"], messages[-1]["peer"])

        def present(rows):
            return [self._present_private(row, cancel) for row in rows]

        def steer_pending(deliver):
            with self._condition:
                if self._state != "running" or self._closing:
                    return
                incoming = self._store.claim_batch(self._config, steer_origin=origin)
                if incoming is None:
                    return
                self._reset_owner_debounce()
                extra_orders, extra_messages, _ = incoming
                seen = {(row["channel"], row["id"]) for row in synced}
                extra_synced = [row for row in self._store.unsynced_think_notifications()
                                if (row["channel"], row["id"]) not in seen]
            try:
                recovery, extra_recovery = self._input_recovery(extra_orders[0], extra_messages[0],
                                                               exclude=recovery_orders)
                extra_context = {"_deliveryId": f"{turn}-steer-{extra_orders[0]}", "inputRecoveryText": recovery,
                                 "thinkOutboundText": self._think_outbound_context(extra_synced)}
                result = deliver(present(extra_messages), extra_context)
            except Exception as exc:
                self._report_error("steer", exc)
                result = "unknown"
            if result == "deferred":
                with self._condition:
                    self._store.finish_batch(extra_orders, "queued", None, {}, executed=False)
                return
            orders.extend(extra_orders)
            messages.extend(extra_messages)
            if result == "accepted":
                steered.extend(extra_orders)
                recovery_orders.extend(extra_recovery)
                synced.extend(extra_synced)
            else:
                uncertain.extend(extra_orders)
        try:
            session = self._current_session()
            with self._condition:
                handoff = self._store.get("handoff")
                originals = self._store.get("selected_originals")
            if originals:
                context["selectedOriginals"] = originals
            if handoff:
                context["handoff"] = handoff
            prompt = self._read_startup_prompt()["text"] if kind == "startup_unread" else ""
            recovery, recovery_orders = self._input_recovery(orders[0], messages[0])
            if recovery:
                context["inputRecoveryText"] = recovery
            turn = "input-" + uuid.uuid4().hex
            with self._condition:
                if any(message.get("source", "owner") == "owner" for message in messages):
                    synced = self._store.unsynced_think_notifications()
                self._delivery = (session, turn, reply_order, messages[-1])
            if synced:
                context["thinkOutboundText"] = self._think_outbound_context(synced)
            context["_steer_pending"] = steer_pending
            self._execute(session, present(messages), kind=kind, prompt=prompt, context=dict(context, _deliveryId=turn),
                          cancel_event=cancel)
            executed = True
            self._guard_cancel()
            status = "completed"
        except Exception as exc:
            if cancel.is_set() or self._cancel.is_set():
                code = getattr(exc, "code", None)
                status = "queued" if code == "dsh_interrupted_before_submit" and not self._cancel.is_set() else "interrupted"
                if code not in ("dsh_interrupted", "dsh_interrupted_before_submit") and not self._cancel.is_set():
                    raise
            else:
                raise
        finally:
            with self._send_lock, self._condition:
                self._delivery = None
                attempts = self._store.deliveries(reply_order)
            sent = [d for d in attempts if d["status"] == "sent"]
            problems = [d for d in attempts if d["status"] != "sent"]
            if (session is None and status == "failed" and not attempts
                    and all(m.get("source", "owner") == "owner" for m in messages)):
                status = "interrupted"
            if status == "queued" and (sent or problems):
                status = "interrupted"
            if problems:
                self._report_error("send_message", RuntimeError(problems[-1]["error"] or "发送结果待核实"))
                if status == "completed":
                    status = "failed"
            reply = "\n\n".join(d["body"] for d in sent) or None
            reply_time = sent[-1]["sent_at"] if sent else None
            references = {} if status == "queued" else self._archive(orders, messages)
            with self._condition:
                self._store.update(last_delivery={"state": problems[-1]["status"] if problems else
                    "sent" if sent else "no_reply" if status == "completed" and
                    self._store.get("last_no_reply_turn") == turn else "silent" if status == "completed" else status,
                    "confirmed": len(sent), "at": time.time()})
                self._store.finish_batch(orders, status, reply, references, executed=executed, reply_at=reply_time,
                                         recovery_orders=recovery_orders, synced=synced, reply_order=reply_order,
                                         interrupted=uncertain + ([] if executed else steered))
            if executed and session is not None and not self._cancel.is_set() and not cancel.is_set():
                self._refresh_session_usage(session, max(orders))

    @staticmethod
    def _think_outbound_context(rows):
        if not rows:
            return ""
        return "【后台已发送给主人】请结合这次来信接着聊，不要重复发送。\n" + "\n\n".join(
            f"【{row['channel']}】{row['body']}" for row in rows)

    def _input_recovery(self, order, message, *, exclude=()):
        if message.get("source", "owner") != "owner":
            return "", []
        with self._condition:
            rows = [row for row in self._store.pending_recovery(message["channel"], message["peer"], order)
                    if row["order_no"] not in exclude]
        if not rows:
            return "", []
        try:
            persona = self._service("persona")
        except PlatformError as exc:
            if exc.code == "service_unavailable":
                return "", []
            raise
        latest = [row["message_id"] for row in rows[:10]]
        text = persona.input_recovery_text(message, latest, len(rows) - len(latest))
        return text, [row["order_no"] for row in rows]

    def _archive(self, orders, messages, *, repair=False):
        """Return references, or None when a repair was deferred by the service gate."""
        references = {}
        try:
            library = self._service("library")
            for order, message in zip(orders, messages):
                with self._condition:
                    sent = [d for d in self._store.deliveries(order) if d["status"] == "sent"]
                for delivery in sent or [None]:
                    try:
                        if delivery:
                            result = library.archive_chat(message, delivery["body"], reply_time=delivery["sent_at"],
                                                          receipt_id=delivery["receipt"])
                        else:
                            result = library.archive_chat(message, None)
                        if isinstance(result, dict):
                            refs = tuple((result.get(k) or {}).get("recordId") for k in ("input", "reply"))
                            references[order] = refs
                            if delivery:
                                with self._condition:
                                    self._store.link_delivery(delivery["request_id"], order, *refs)
                    except Exception as exc:
                        if repair and isinstance(exc, PlatformError) and exc.code == "service_unavailable":
                            return None
                        self._report_error("archive_chat", exc, archive=True)
        except Exception as exc:
            if repair and isinstance(exc, PlatformError) and exc.code == "service_unavailable":
                return None
            self._report_error("archive_chat", exc, archive=True)
        return references

    @staticmethod
    def _material_context(material, prior, *, archived_ids_only=False):
        sources = []
        for row in material:
            message = row.message
            sent_at = datetime.fromtimestamp(message["time"], timezone.utc).isoformat()
            if row.include_input:
                source = message.get("source", "owner")
                sources.append({"id": row.input_ref or ("" if archived_ids_only else f"input-{row.order}"),
                                "source": source, "sender": message.get("sender", source), "sentAt": sent_at,
                                "receivedAt": message.get("receivedAt"), "channel": message["channel"],
                                "channelMessageId": message["id"], "replyTo": message.get("replyTo"),
                                "attachments": message["attachments"], "text": message["text"]})
            if row.reply is not None:
                replied = datetime.fromtimestamp(row.reply_at, timezone.utc).isoformat() if row.reply_at is not None else "未记录"
                sources.append({"id": row.reply_ref or ("" if archived_ids_only else f"reply-{row.order}"),
                                "source": "assistant", "sender": "助手", "sentAt": replied, "receivedAt": replied,
                                "channel": message["channel"], "replyTo": row.input_ref, "text": row.reply})
        return {"sourceMessages": sources, "priorHandoff": prior or "",
                "fixedRange": {"fromSeq": material[0].order if material else 0, "toSeq": material[-1].order if material else 0,
                               "cutoffAt": datetime.now(timezone.utc).isoformat()}}

    @staticmethod
    def _format_sleep_interruption(interruption):
        if not isinstance(interruption, dict) or not interruption:
            return ""
        parts = []
        if interruption.get("thinkCancellationRequested"):
            parts.append("正在运行的思考对话（think）")
        work = interruption.get("work")
        if isinstance(work, dict):
            title = work.get("title") or work.get("id") or "未命名工作"
            state = work.get("state") or "stopped"
            parts.append(f"独立工作「{title}」（{work.get('id', '')}，状态：{state}）")
        return "；".join(parts)

    def _maintenance_output(self, session, messages, *, kind, context, parser, note=""):
        prompt = self._handoff_prompt() if kind == "handoff" else self._config["dreamPrompt"]
        if kind == "handoff" and note:
            prompt += f"\n\n【主人留言】{note}"
        if kind == "dream":
            details = self._format_sleep_interruption(context.get("sleepInterruption") if isinstance(context, dict) else None)
            if details:
                prompt += (
                    f"\n\n【入睡强制终止说明】到点睡觉时仍有未结束的后台任务，Core 已强制终止（{details}）。"
                    "本次做梦只需整理当前现状、把中断位置和未完事项写进交接便签，"
                    "不要继续推进或补完这些工作，全部留到明天再说。"
                )
        result = self._execute(session, messages, kind=kind, prompt=prompt, context=context)
        try:
            return parser(result)
        except ValueError as exc:
            problem = str(exc)[:1500]
            review_kind = "idle" if kind == "handoff" else "dream"
            try:
                persona = self._service("persona")
            except PlatformError as error:
                if error.code != "service_unavailable":
                    raise
                persona = None
            feedback = persona.maintenance_feedback(review_kind, problem, context=context) if persona else (
                f"上次输出校验未通过：\n{problem}\n请在同一固定范围内修正，不扩大来源。"
            )
            if kind == "handoff":
                feedback += "\n请按下面的交接要求修正，直接输出纯文本便签。\n" + prompt
            else:
                feedback += "\n" + prompt
            self._context.logger.info("%s 校验失败，在同一分析会话修正一次", kind)
            result = self._execute(session, messages, kind=kind, prompt=feedback, context=context)
            return parser(result)


    @staticmethod
    def _parse_handoff(summary, sources):
        if not summary.lstrip().startswith(("{", "[")):
            if len(summary) > CORE_DEFAULTS["handoffMaxChars"]:
                raise ValueError("交接摘要超出字数限制，请缩短后再换聊")
            return summary, []
        result = json.loads(summary)
        if not isinstance(result, dict):
            raise ValueError("换聊结果需要 JSON 对象")
        summary = result.get("handoff")
        ids = result.get("selectedOriginals", [])
        available = {row["id"]: row for row in sources}
        if (not isinstance(summary, str) or not summary.strip() or len(summary) > CORE_DEFAULTS["handoffMaxChars"]
                or not isinstance(ids, list) or len(ids) > CORE_DEFAULTS["selectedOriginalLimit"]
                or any(not isinstance(key, str) or key not in available for key in ids)):
            raise ValueError("换聊需要限长的交接摘要，保留原话须在数量限制内引用本批材料编号")
        return summary, [available[key] for key in dict.fromkeys(ids)]

    def _handoff(self, note=""):
        current = self._current_session()
        with self._condition:
            end = self._store.latest_settled()
        # Summarize directly inside the current daily session (reusing full context & prompt cache),
        # without sending any message to the owner, then open a fresh daily session seeded with the note.
        with self._condition:
            material = self._store.material_after(self._store.get("handoff_cursor", 0))
            previous = self._store.get("last_originals", [])
        # Keep references for validation locally. The daily session already contains the dialogue.
        sources = list(previous) + self._material_context(material, None)["sourceMessages"]
        summary, originals = self._maintenance_output(current, [], kind="handoff", context={}, note=note,
            parser=lambda result: self._parse_handoff(result, sources))
        candidate = self._open_session(context={"handoff": summary, "selectedOriginals": originals})
        if candidate == current:
            raise RuntimeError("DSH 未建立新的日常会话，继续使用当前会话")
        self._guard_cancel()
        with self._condition:
            self._store.update(**self._handoff_fields(candidate, summary, originals, end))

    def allow_dream_evidence(self, session, result):
        with self._condition:
            self.require_dream(session, result["taskId"])
            self._active_dream.setdefault("evidence", set()).update(result.get("artifactRefs", []))

    def require_dream(self, session, task=None, *, evidence=None):
        with self._condition:
            active = self._active_dream
            if not active or active["session"] != session or self._cancel.is_set():
                raise PlatformError("dream_scope_inactive", "做梦会话已结束", 403)
            if task is not None and task.removeprefix("task-result:") not in active["tasks"]:
                raise ValueError("只能查阅本批任务结论")
            if evidence is not None and evidence not in active.get("evidence", set()):
                raise ValueError("只能读取本批已查阅任务结论列出的证据")

    def read_dream_dialogue(self, session, offset=0, char_offset=0):
        if (type(offset) is not int or offset < 0 or type(char_offset) is not int or char_offset < 0):
            raise ValueError("对话页码或正文位置无效")
        with self._condition:
            active = self._active_dream
            if active is None or session != active["session"] or self._cancel.is_set():
                raise PlatformError("dream_scope_inactive", "做梦对话工具仅接受当前做梦会话", 403)
            refs = active["refs"]
            start = (offset, char_offset)
            if start > active.get("cursor", (0, 0)):
                raise ValueError("请从上一页返回的 next 位置继续阅读")
        if offset > len(refs) or (offset == len(refs) and char_offset):
            raise ValueError("对话位置超出当日范围")
        library = self._maintenance_library()
        items = []
        budget = 12000
        while offset < len(refs) and len(items) < 12 and budget:
            ref = refs[offset]
            record = library.archived_message(ref)
            body = record["text"]
            if char_offset and char_offset >= len(body):
                raise ValueError("正文位置超出原话范围")
            part = body[char_offset:char_offset+budget]
            item = {key: record[key] for key in ("sender", "direction", "sentAt", "channel", "replyTo")
                    if key in record}
            item.update(id=ref, text=part)
            item["attachments"] = []
            for attachment in record.get("attachments", [])[:8]:
                if not isinstance(attachment, dict):
                    continue
                data = attachment.get("data")
                values = {**attachment, **data} if isinstance(data, dict) else attachment
                item["attachments"].append({
                    "type": str(attachment.get("type", ""))[:40],
                    "name": str(values.get("name") or values.get("filename") or "")[:120],
                    "summary": str(values.get("summary") or "")[:200],
                })
            items.append(item)
            budget -= len(part)
            char_offset += len(part)
            if char_offset < len(body):
                item["continued"] = True
                break
            char_offset = 0
            offset += 1
        with self._condition:
            if self._active_dream is not active or self._cancel.is_set():
                raise PlatformError("dream_scope_inactive", "做梦会话已结束", 403)
            active["read"].update(item["id"] for item in items)
            active["cursor"] = max(active.get("cursor", (0, 0)), (offset, char_offset))
        next_page = {"offset": offset, "charOffset": char_offset} if offset < len(refs) else None
        return {"day": active["day"], "total": len(refs), "items": items, "next": next_page}

    def _handoff_fields(self, session, text, originals, end):
        self._usage_checked = None
        return dict(session_id=session, handoff=text, last_handoff=text, selected_originals=originals,
                    last_originals=originals, handoff_cursor=end, handoff_attempt_order=end,
                    turns_since_handoff=0, session_usage=None)

    def _stop_background_for_dream(self, owner_at):
        with self._condition:
            if self._state != "running" or (owner_at is not None and self._store.has_queued_owner()):
                return None
            self._think_stop_unconfirmed = False
            work_id = self._work.interrupt_for_dream()
            think_interrupted = self._think_cancel is not None
            if self._think_cancel is not None:
                self._think_cancel.set()
            deadline = time.monotonic() + DREAM_INTERRUPT_TIMEOUT
            while self._think_active or self._work.busy():
                if self._state != "running" or self._closing or (
                    owner_at is not None and self._store.has_queued_owner()
                ):
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("等待后台轮次中断确认超时，本次做梦延后")
                self._condition.wait(timeout=remaining)
            if self._think_stop_unconfirmed or not self._work.dream_stop_confirmed():
                raise RuntimeError("后台轮次的中断结果待核实，本次不启动做梦")
            if self._state != "running" or (owner_at is not None and (
                owner_at != self._store.get("last_owner_message_at") or self._store.has_queued_owner()
            )):
                return None
            stopped = {}
            if think_interrupted:
                stopped["thinkCancellationRequested"] = True
            if work_id is not None:
                work = self._work.task_status(work_id)
                stopped["work"] = {key: work[key] for key in ("id", "title", "state", "result")}
            return stopped

    def _dream(self, zone, day, end, refs, owner_at=None):
        stopped = self._stop_background_for_dream(owner_at)
        if stopped is None:
            return
        self._guard_cancel()
        library = self._maintenance_library()
        try:
            persona = self._service("persona")
        except PlatformError as exc:
            if exc.code != "service_unavailable":
                raise
            persona = None
        with self._condition:
            current = self._store.get("session_id")
            prior = self._store.get("last_handoff") or self._store.get("handoff")
        cutoff = time.time()
        tasks = self._work.dream_tasks(self._store.get("dream_task_cutoff", self._store.get("last_dream_at") or 0), cutoff) if self._work else []
        context = {"batchTasks": tasks, "priorHandoff": prior or "", "dreamDialogue": {"date": day, "count": len(refs),
                    "tool": "dream_read_dialogue"},
                   "fixedRange": {"fromSeq": self._store.dream_start(refs), "toSeq": end, "cutoffAt": datetime.now(timezone.utc).isoformat()}}
        if stopped:
            context["sleepInterruption"] = stopped
        diary = library.dream_diary(day)
        context.update(day=day, timezone=str(zone), existingDiary=diary["existingDiary"])
        summaries = persona.stage_summaries() if persona else None
        if summaries is not None:
            context["currentStageSummaries"] = summaries
        session = self._open_session(kind="dream", context=context)
        if session == current:
            raise RuntimeError("DSH 未建立独立的做梦会话")
        active = {"session": session, "day": day, "refs": refs, "read": set(), "tasks": {t["id"] for t in tasks}}
        request_id = f"dream-{uuid.uuid4().hex}"

        def parse(raw):
            result = json.loads(raw)
            if not isinstance(result, dict) or not isinstance(result.get("diary"), dict):
                raise ValueError("做梦结果需要 memories 数组和 diary 对象")
            with self._condition:
                source_ids = [ref for ref in refs if ref in active["read"]]
            if not source_ids or active.get("cursor") != (len(refs), 0):
                raise ValueError(f"请先调用 dream_read_dialogue 读完本批对话，继续位置 {active.get('cursor', (0, 0))}")
            handoff, originals = self._parse_handoff(json.dumps(
                {"handoff": result.get("handoff"), "selectedOriginals": result.get("selectedOriginals", [])}),
                [{"id": ref} for ref in source_ids])
            originals = [{"id": item["id"], **{key: value for key, value in library.archived_message(item["id"]).items()
                          if key in ("sender", "sentAt", "channel", "replyTo", "text")}} for item in originals]
            if sum(len(item["text"]) for item in originals) > 24000:
                raise ValueError("保留原话总长度超过 24000 字，请缩小选择范围")
            raw_memories = result.get("memories")
            revised_ids = [item.get("id") for item in (raw_memories if isinstance(raw_memories, list) else [])
                           if isinstance(item, dict) and "id" in item]
            if revised_ids:
                snapshot_fn = getattr(library, "dream_revision_snapshot", None)
                revision_snapshot = snapshot_fn(revised_ids) if callable(snapshot_fn) else library.dream_memories()
            else:
                revision_snapshot = []
            entry = {**result["diary"], "day": day, "expectedVersion": diary["diaryExpected"]}
            entries = library.validate_dream_output(raw_memories, entry, existing_memories=revision_snapshot, source_ids=source_ids)
            prepared = persona.prepare_dream_summaries(result, summaries, request_id) if persona else None
            return entries, entry, prepared, source_ids, handoff, originals, revision_snapshot

        with self._condition:
            self._active_dream = active
        try:
            entries, entry, prepared, source_ids, handoff, originals, revision_snapshot = self._maintenance_output(
                session, [], kind="dream", context=context, parser=parse)
        finally:
            with self._condition:
                self._active_dream = None
        opening = {"handoff": handoff, "selectedOriginals": originals}
        if prepared is not None:
            update, _ = prepared
            opening["currentStageSummaries"] = {**summaries, **update, "version": summaries["version"] + 1}
        candidate = self._open_session(context=opening)
        if candidate in (current, session):
            raise RuntimeError("DSH 未建立新的日常会话，保留当前会话")
        self._guard_cancel()

        def publish():
            return library.publish_dream(entries, entry, request_id=request_id, source_ids=source_ids, existing_memories=revision_snapshot)

        if persona:
            persona.publish_dream_summaries(prepared, publish_library=publish)
        else:
            publish()
        with self._condition:
            fields = self._handoff_fields(candidate, handoff, originals, end)
            self._think_usage_checked = None
            self._store.finish_dream(zone, day, end, time.time(), covered=refs, **fields,
                                     dream_task_cutoff=cutoff, think_session_id=None, think_generation=request_id,
                                     think_turns_since_handoff=0, think_session_usage=None,
                                     think_handoff_attempt_seq=self._store.latest_think_settled())
        if hasattr(library, "reinforce"):
            try:
                library.reinforce()
            except Exception as exc:
                self._report_error("reinforce", exc)
