"""Service and HTTP behavior of the assistant against controlled local dependencies."""
from contextlib import closing
import json
from datetime import datetime, timedelta, timezone
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "xixi-core"))

from xixi_core.platform.app import CoreApp
from xixi_core.platform.errors import PlatformError
from xixi_core.modules.persona import PersonaStore


def message(message_id, *, when=None, text=None, attachments=None):
    return {"id": message_id, "channel": "test", "peer": "owner", "time": time.time() if when is None else when,
            "text": message_id if text is None else text, "attachments": attachments or []}


class MessageBridge:
    def __init__(self):
        self.windows = []
        self.sent = []
        self.puller = lambda _stop, _start: []

    def pull_unread(self, stopped_at, started_at, *, cancel_event=None):
        self.cancel_event = cancel_event
        self.windows.append((stopped_at, started_at))
        return self.puller(stopped_at, started_at)

    def send(self, incoming, reply):
        self.sent.append((incoming["id"], reply))
        return {"id": f"reply-{incoming['id']}"}


class DshBridge:
    def __init__(self):
        self.sessions = []
        self.calls = []
        self.dream_pages = []
        self.blocks = {}
        self.fail_next_open = False

    def block(self, kind, *, wait_for_release=False):
        entered, release = threading.Event(), threading.Event()
        self.blocks[kind] = (entered, release, wait_for_release)
        return entered, release

    def open_session(self, current=None, *, kind="daily", context=None):
        if current is None:
            if self.fail_next_open and kind == "daily":
                self.fail_next_open = False
                raise RuntimeError("新会话创建失败")
            current = f"session-{len(self.sessions) + 1}"
            self.sessions.append(current)
        if current not in self.sessions:
            raise RuntimeError("当前会话不可打开")
        return current

    def execute(self, session, messages, *, kind="chat", prompt="", context=None, cancel_event=None):
        context = dict(context or {})
        turn = context.pop("_deliveryId", None)
        context.pop("_steer_pending", None)
        self.calls.append((session, kind, messages, prompt, context))
        blocked = self.blocks.pop(kind, None)
        if blocked:
            entered, release, wait_for_release = blocked
            entered.set()
            deadline = time.monotonic() + 8
            while not release.wait(0.01):
                if not wait_for_release and cancel_event and cancel_event.is_set():
                    raise PlatformError("dsh_interrupted", "模拟取消执行", 409)
                if time.monotonic() >= deadline:
                    raise RuntimeError("测试未释放执行")
        if kind == "handoff":
            return "已核对需交接的事项"
        if kind == "review":
            return ""
        if kind == "think":
            return "思考完成"
        if kind == "dream":
            page = self.read_dream(session)
            source = page["items"][0]["id"]
            self.dream_pages.append(page)
            while page["next"]:
                cursor = page["next"]
                page = self.read_dream(session, cursor["offset"], cursor["charOffset"])
                self.dream_pages.append(page)
            return json.dumps({"memories": [{"title": "已知事实", "body": "主人说过的话", "category": "事实与经历",
                                             "sourceRefs": [source] if source else []}],
                               "diary": {"title": "今日回顾", "body": "日记正文"},
                               "handoff": "做梦交接便签"}, ensure_ascii=False)
        text = "回复 " + "/".join(item["id"] for item in messages)
        self.send(session, turn, turn + "-call", messages[-1], text)
        return ""


class Library:
    def __init__(self):
        self.archived = []
        self.published = []
        self.timezone = timezone.utc
        self.diaries = {}
        self.records = {}

    def archive_chat(self, incoming, reply, *, reply_time=None, receipt_id=None):
        self.archived.append((incoming, reply))
        key = f"archive-{incoming['id']}"
        self.records[key] = {**incoming, "sentAt": datetime.fromtimestamp(incoming["time"], timezone.utc).isoformat()}
        if reply:
            self.records[f"archive-reply-{incoming['id']}"] = dict(
                text=reply, channel=incoming["channel"], replyTo=key,
                sentAt=datetime.fromtimestamp(reply_time, timezone.utc).isoformat())
        return {"input": {"recordId": key},
                "reply": {"recordId": f"archive-reply-{incoming['id']}"} if reply else None}

    def archived_message(self, ref):
        return self.records[ref]

    def dream_diary(self, day):
        existing = self.diaries.get(day)
        return {"day": day, "existingDiary": existing, "diaryExpected": existing["version"] if existing else 0}

    def dream_memories(self):
        return [{"id": "memory-1", "title": "已有记忆", "version": 2}]

    @staticmethod
    def validate_dream_output(memories, diary, *, existing_memories, source_ids):
        if not isinstance(memories, list) or not diary.get("body"):
            raise ValueError("记忆或日记格式错误")
        if any(not set(item.get("sourceRefs", [])) <= set(source_ids) for item in memories):
            raise ValueError("来源超出固定范围")
        return memories

    def publish_dream(self, memories, diary, *, request_id, source_ids, existing_memories=None):
        self.published.append((memories, diary, source_ids, request_id))


def provider(name, service):
    class Module:
        def start(self, context):
            context.services.provide(name, service)

        def stop(self):
            pass
    return Module


class AssistantAcceptance(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="xixi-assistant-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        shutil.copytree(ROOT / "plugins" / "assistant", self.root / "plugins" / "assistant")
        self.cfg = self.root / "platform.json"
        self.data = self.root / "data"
        self.messages, self.dsh, self.library = MessageBridge(), DshBridge(), Library()
        self.dsh.read_dream = lambda *args: self.app.services.get("assistant").read_dream_dialogue(*args)
        self.dsh.send = lambda *args: self.app.services.get("assistant").send_outbound(*args)
        self.builtins = {"message_bridge": provider("message_bridge", self.messages),
                         "dsh_bridge": provider("dsh_bridge", self.dsh), "library": provider("library", self.library)}
        self.config = {"http": {"host": "127.0.0.1", "port": 0}, "plugins_dir": "plugins", "modules": {
            name: {"enabled": True, "config": {}} for name in (*self.builtins, "assistant")}}
        self.config["modules"]["assistant"]["config"].update(automaticHandoff=False, automaticDream=False,
                                                               maxBatchMessages=1, ownerDebounceSeconds=0)
        self.cfg.write_text(json.dumps(self.config), encoding="utf-8")
        self.open_app()

    def open_app(self):
        self.app = CoreApp(self.cfg, self.data, builtins=self.builtins)
        self.addCleanup(self.app.close)
        self.app.start()

    def call(self, path, method="POST", request=None):
        return self.app.manager.dispatch_http("assistant", method, path, request)

    def status(self):
        return self.call("/status", "GET")

    def wait_for(self, predicate):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"助手状态未在时限内达到预期：{self.status()}")

    def idle(self):
        def is_idle():
            status = self.status()
            return not (status["activity"] or status["requested"] or status["queue_depth"])
        self.wait_for(is_idle)

    def start_receiving(self):
        self.assertEqual(self.status()["state"], "not_started")
        self.assertEqual(self.call("/start")["state"], "running")
        self.idle()

    def receive(self, incoming):
        return self.app.services.get("assistant").receive(incoming)

    def history(self):
        return [(kind, [item["id"] for item in inputs]) for _, kind, inputs, _, _ in self.dsh.calls]

    def test_receipts_survive_failure_duplicate_and_restart(self):
        self.start_receiving()
        captured = []
        def run(session, messages, **kw):
            turn = kw["context"]["_deliveryId"]
            args = (session, turn, "req", messages[-1], "first")
            captured.append(args)
            first = self.dsh.send(*args)
            self.assertEqual(first, self.dsh.send(*args))
            self.dsh.send(session, turn, "other", messages[-1], "second")
            raise RuntimeError("after send")
        self.dsh.execute = run
        self.receive(message("owner"))
        self.idle()
        self.assertEqual(self.messages.sent, [("owner", "first"), ("owner", "second")])
        self.assertEqual([r for _, r in self.library.archived], ["first", "second"])
        self.assertEqual(self.status()["last_delivery"]["confirmed"], 2)
        self.assertEqual(self.status()["last_error"]["operation"], "chat")
        self.app.close()
        self.open_app()
        self.idle()
        self.assertEqual(self.dsh.send(*captured[0])["status"], "sent")
        self.assertEqual(len(self.messages.sent), 2)

    def test_uncertain_is_not_silence_and_blocks_second_attempt(self):
        self.start_receiving()
        attempts = []
        def timeout(*args):
            attempts.append(1)
            raise PlatformError("onebot_timeout", "timeout", 504)
        self.messages.send = timeout
        def run(session, messages, **kw):
            for key in ("a", "b"):
                result = self.dsh.send(session, kw["context"]["_deliveryId"], key, messages[-1], "same")
                self.assertEqual(result["status"], "unknown")
            return ""
        self.dsh.execute = run
        self.receive(message("owner"))
        self.idle()
        self.assertEqual(attempts, [1])
        self.assertEqual(self.status()["last_delivery"]["state"], "unknown")
        self.dsh.execute = lambda *a, **kw: "private final text"
        self.receive(message("silent"))
        self.idle()
        self.assertEqual(self.status()["last_delivery"]["state"], "silent")
        self.assertEqual(attempts, [1])

    def test_reconnect_partial_and_account_retry(self):
        self.start_receiving()
        requests = []
        incoming = message("gap")
        def pull(start, end, **kwargs):
            requests.append(kwargs.get("accounts"))
            if len(requests) == 1:
                return {"messages":[incoming], "failures":{"33":"missing anchor"}}
            return [incoming]
        self.messages.pull_unread = pull
        assistant = self.app.services.get("assistant")
        assistant.channel_link(False, time.time()-1)
        assistant.channel_link(True, time.time())
        self.idle()
        self.assertEqual(self.status()["startup_unread"]["state"], "failed")
        self.assertEqual(self.history(), [("chat", ["gap"])])
        self.call("/startup-unread")
        self.idle()
        self.assertEqual(requests, [None, ["33"]])
        self.assertFalse(self.status()["startup_unread_retry_available"])
        self.assertEqual(len(self.messages.sent), 1)

    def test_handoff_repairs_once_without_sending_or_resending_history(self):
        self.start_receiving()
        self.receive(message("before"))
        self.idle()
        calls = []
        def summarize(session, messages, **kwargs):
            self.assertTrue(kwargs["prompt"].endswith("【主人留言】总结重点"))
            calls.append((session, messages, kwargs["context"]))
            return '{"handoff":"x","selectedOriginals":["bad"]}' if len(calls)==1 else "fixed"
        self.dsh.execute = summarize
        from flask import Flask, request
        with Flask(__name__).test_request_context("/handoff", method="POST", json={"note": "总结重点"}):
            self.call("/handoff", request=request)
        self.idle()
        self.assertEqual(calls, [("session-1", [], {})]*2)
        self.assertEqual(len(self.messages.sent), 1)
        self.assertEqual(self.status()["session_id"], "session-2")

    def test_stop_drains_current_and_pull_orders_old_unread_and_realtime(self):
        with self.assertRaises(PlatformError) as stopped:
            self.receive(message("before"))
        self.assertEqual(stopped.exception.code, "assistant_not_running")
        self.start_receiving()
        self.assertEqual(self.status()["startup_unread"]["state"], "first_start")
        self.assertEqual(len(self.messages.windows), 1)
        self.assertIsNone(self.messages.windows[0][0])
        self.assertEqual(self.dsh.calls, [])

        entered, release = self.dsh.block("chat", wait_for_release=True)
        self.addCleanup(release.set)
        self.assertTrue(self.receive(message("in-flight"))["accepted"])
        self.assertTrue(entered.wait(3))
        self.receive(message("ordinary"))
        self.assertEqual(self.call("/stop")["state"], "stopping")
        with self.assertRaises(PlatformError):
            self.receive(message("while-stopping"))
        release.set()
        self.wait_for(lambda: self.status()["state"] == "not_started")
        self.assertEqual(self.history(), [("chat", ["in-flight"])])
        self.assertEqual(self.status()["queue_depth"], 1)
        self.assertEqual(self.messages.sent, [("in-flight", "回复 in-flight")])

        pull_entered, pull_release = threading.Event(), threading.Event()
        self.addCleanup(pull_release.set)
        original_attachment = [{"type": "image", "reference": "pulled-copy"}]

        def pull(stopped_at, started_at):
            self.assertLessEqual(stopped_at, started_at)
            pull_entered.set()
            if not pull_release.wait(4):
                raise RuntimeError("测试未释放补收")
            second = math.floor(started_at)
            return [message("late-unread", when=second + 0.8),
                    message("ordinary", when=second + 0.5),
                    message("shared", when=second + 0.2, attachments=original_attachment),
                    message("shared", when=second + 0.2, attachments=original_attachment)]

        self.messages.puller = pull
        self.call("/start")
        self.assertTrue(pull_entered.wait(3))
        self.receive(message("realtime"))
        self.receive(message("shared", attachments=[{"type": "image", "reference": "realtime-copy"}]))
        self.assertEqual(self.status()["queue_depth"], 3)
        self.assertEqual(len(self.dsh.calls), 1)
        pull_release.set()
        self.idle()
        self.assertEqual(self.history(), [("chat", ["in-flight"]), ("chat", ["ordinary"]),
                                         ("startup_unread", ["shared"]), ("startup_unread", ["late-unread"]),
                                         ("chat", ["realtime"])])
        self.assertEqual(self.dsh.sessions, ["session-1"])
        self.assertEqual(self.dsh.calls[2][2][0]["attachments"], original_attachment)
        self.assertEqual([self.dsh.calls[index][4]["batch_number"] for index in (2, 3)], [1, 2])
        self.assertFalse(self.dsh.calls[2][4]["shutdown"]["estimated"])
        self.assertIn("停机期间", self.dsh.calls[2][3])
        self.assertEqual(self.dsh.calls[4][3:], ("", {}))
        self.assertEqual(self.receive(message("shared")), {"accepted": False, "duplicate": True})

    def test_failure_unblocks_realtime_and_explicit_retry_uses_saved_window(self):
        self.start_receiving()
        self.call("/stop")
        failed, released = threading.Event(), threading.Event()
        self.addCleanup(released.set)

        def fail(_stop, _start):
            failed.set()
            released.wait(4)
            raise RuntimeError("消息页不完整")

        self.messages.puller = fail
        self.call("/start")
        self.assertTrue(failed.wait(3))
        self.receive(message("now"))
        released.set()
        self.idle()
        status = self.status()
        self.assertEqual(status["startup_unread"]["state"], "failed")
        self.assertIn("消息页不完整", status["startup_unread"]["error"])
        self.assertTrue(status["startup_unread_retry_available"])
        self.assertEqual(self.history(), [("chat", ["now"])])
        self.assertEqual(len(self.messages.windows), 2)

        self.messages.puller = lambda _stop, start: [message("late", when=start)]
        self.call("/startup-unread")
        self.idle()
        self.assertEqual(self.messages.windows[2], self.messages.windows[1])
        self.assertEqual(self.history()[-1], ("startup_unread", ["late"]))
        self.assertFalse(self.status()["startup_unread_retry_available"])

    def test_manual_handoff_note_only_in_summary_prompt(self):
        from flask import Flask, request
        self.start_receiving()
        self.receive(message("intro"))
        self.idle()
        for note in ("  记住这句话  ", "   "):
            with Flask(__name__).test_request_context("/handoff", method="POST", json={"note": note}):
                self.call("/handoff", request=request)
            self.idle()
            prompt = self.dsh.calls[-1][3]
            if note.strip():
                self.assertTrue(prompt.endswith("\n\n【主人留言】记住这句话"))
            else:
                self.assertNotIn("【主人留言】", prompt)
            self.receive(message("after-" + str(len(self.dsh.calls))))
            self.idle()
            expected = "已核对需交接的事项"
            self.assertEqual(self.dsh.calls[-1][-1]["handoff"], expected)

    def test_handoff_commits_only_after_new_session_works(self):
        self.start_receiving()
        self.receive(message("intro"))
        self.idle()
        entered, release = self.dsh.block("handoff")
        self.addCleanup(release.set)
        self.call("/handoff")
        self.assertTrue(entered.wait(3))
        self.receive(message("waits-for-new"))
        self.assertEqual(self.status()["activity"], "handoff")
        self.assertEqual(self.status()["session_id"], "session-1")
        self.assertEqual(len(self.dsh.calls), 2)
        release.set()
        self.idle()
        self.assertEqual(self.dsh.calls[-1][0], "session-2")
        self.assertEqual(self.dsh.calls[-1][3:], ("", {"handoff": "已核对需交接的事项"}))

        entered, release = self.dsh.block("handoff")
        self.addCleanup(release.set)
        self.dsh.fail_next_open = True
        self.call("/handoff")
        self.assertTrue(entered.wait(3))
        self.receive(message("waits-for-old"))
        release.set()
        self.idle()
        self.assertEqual(self.status()["session_id"], "session-2")
        self.assertEqual(self.dsh.calls[-1][0], "session-2")
        self.assertEqual(self.dsh.calls[-1][3:], ("", {}))
        self.assertEqual(self.status()["last_error"]["operation"], "handoff")

    def test_large_handoff_reuses_daily_and_validates_selected_source_locally(self):
        self.start_receiving()
        first = message("first")
        first["text"] = "a" * 35000
        second = {**message("second"), "text": "b" * 35000}
        for row in (first, second):
            self.receive(row)
            self.idle()
        review_batches = []
        execute = self.dsh.execute

        def summarize(session, messages, **kwargs):
            if kwargs["kind"] == "handoff":
                context = kwargs["context"]
                review_batches.append(context)
                return json.dumps({"handoff": "继续", "selectedOriginals": ["archive-first"]})
            return execute(session, messages, **kwargs)

        self.dsh.execute = summarize
        self.call("/handoff")
        self.idle()
        self.assertEqual(review_batches, [{}])
        self.receive(message("third"))
        self.idle()
        self.assertEqual(self.dsh.calls[-1][4]["selectedOriginals"][0]["text"], first["text"])

    def test_dream_publishes_memory_and_diary_and_serializes_chat(self):
        self.start_receiving()
        self.receive(message("first"))
        self.idle()
        entered, release = self.dsh.block("dream")
        self.addCleanup(release.set)
        self.call("/dream")
        self.assertTrue(entered.wait(3))
        self.receive(message("after"))
        self.assertEqual(self.status()["activity"], "dream")
        self.assertEqual(self.status()["queue_depth"], 1)
        self.assertEqual(self.messages.sent, [("first", "回复 first")])
        release.set()
        self.idle()
        memories, diary, source_ids, _ = self.library.published[0]
        self.assertEqual(memories[0]["sourceRefs"], ["archive-first"])
        self.assertEqual(diary["body"], "日记正文")
        self.assertEqual(source_ids, ["archive-first", "archive-reply-first"])
        self.assertNotIn("existingMemories", self.dsh.calls[1][4])
        self.assertEqual(self.dsh.calls[1][0], "session-2")
        self.assertEqual(self.dsh.calls[1][2], [])
        self.assertNotIn("sourceMessages", self.dsh.calls[1][4])
        self.assertEqual(self.dsh.calls[2][0], "session-3")
        self.assertEqual(self.dsh.calls[2][4]["handoff"], "做梦交接便签")
        self.assertEqual(self.status()["next_dream_at"] - self.status()["last_dream_at"], 12 * 3600)
        with self.assertRaises(PlatformError) as too_soon:
            self.call("/dream")
        self.assertEqual(too_soon.exception.code, "dream_interval")

    def test_dream_does_not_publish_when_daily_open_fails(self):
        self.start_receiving()
        self.receive(message("before"))
        self.idle()
        self.dsh.fail_next_open = True
        self.call("/dream")
        self.idle()
        self.assertEqual(self.status()["session_id"], "session-1")
        self.assertIsNone(self.status()["last_dream_at"])
        self.assertEqual(self.library.published, [])
        self.call("/dream")
        self.idle()
        self.assertNotEqual(self.status()["session_id"], "session-1")
        self.assertEqual(len(self.library.published), 1)

    def test_failed_dream_releases_normal_queue_on_original_session(self):
        self.start_receiving()
        self.receive(message("before"))
        self.idle()
        original = self.status()["session_id"]
        entered, release = self.dsh.block("dream")
        self.addCleanup(release.set)
        self.call("/dream")
        self.assertTrue(entered.wait(3))
        self.receive(message("during"))
        self.assertEqual(self.app.manager.stop("library")["state"], "stopped")
        release.set()
        self.idle()
        self.assertEqual(self.status()["last_error"]["operation"], "dream")
        self.assertEqual(self.status()["session_id"], original)
        self.assertEqual(self.dsh.calls[-1][0], original)
        self.assertEqual(self.dsh.calls[-1][3:], ("", {}))
        self.assertEqual(self.messages.sent[-1], ("during", "回复 during"))

    def test_dream_reads_across_dates_and_keeps_fixed_range_on_correction(self):
        self.start_receiving()
        old_day = datetime.now(self.library.timezone).date() - timedelta(days=2)
        today = datetime.now(self.library.timezone).date().isoformat()
        stamp = datetime.combine(old_day, datetime.min.time(), self.library.timezone).timestamp() + 3600
        self.library.diaries[today] = {"id": "existing", "version": 3, "title": "今日已有记录", "body": "今日已有日记"}
        self.receive(message("old-owner", when=stamp))
        self.idle()
        self.receive(message("today-owner"))
        self.idle()

        execute = self.dsh.execute
        attempts = []

        def make_one_validation_error(session, messages, **kwargs):
            if kwargs["kind"] == "dream":
                attempts.append((session, messages, kwargs["prompt"], kwargs["context"]))
                if len(attempts) == 1:
                    self.dsh.read_dream(session)
                    return json.dumps({"handoff": "test", "memories": [{"sourceRefs": ["outside"]}], "diary": {"body": "bad"}})
            return execute(session, messages, **kwargs)

        self.dsh.execute = make_one_validation_error
        self.call("/dream")
        self.idle()
        self.assertEqual(len(attempts), 2)
        initial, retry = attempts
        self.assertEqual(initial[0], retry[0])
        self.assertEqual(initial[1], retry[1])
        self.assertEqual(initial[3], retry[3])
        self.assertIn("来源超出固定范围", retry[2])
        self.assertEqual(initial[3]["day"], today)
        self.assertEqual(initial[3]["existingDiary"]["version"], 3)
        self.assertNotIn("sourceMessages", initial[3])
        # Include the older inbound with its later reply.
        self.assertEqual(set(self.library.published[0][2]),
                         {"archive-old-owner", "archive-reply-old-owner", "archive-today-owner", "archive-reply-today-owner"})
        self.assertEqual(self.library.published[0][1]["expectedVersion"], 3)
        self.assertEqual(len(self.library.published), 1)

        self.assertEqual(self.app.close(), [])
        database = self.data / "modules" / "assistant" / "assistant.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            progress = json.loads(db.execute("SELECT data FROM meta WHERE key='dream_coverage:UTC'").fetchone()[0])
        self.assertEqual(progress["floor"], 0)
        self.assertEqual(progress["through"], 2)
        self.assertIsNone(progress["attempt_order"])

    def test_dream_material_preserves_reply_time_and_channel(self):
        self.start_receiving()
        incoming = message("original")
        incoming["replyTo"] = {"messageId": "quoted", "text": "真实引用"}
        incoming["attachments"] = [{"type": "image", "data": {"filename": "现场.png", "summary": "窗口截图", "url": "omitted"}}]
        self.receive(incoming)
        self.idle()
        self.call("/dream")
        self.idle()
        source, reply = self.dsh.dream_pages[0]["items"]
        self.assertEqual(source["attachments"], [{"type": "image", "name": "现场.png", "summary": "窗口截图"}])
        self.assertEqual(source["replyTo"], incoming["replyTo"])
        self.assertEqual(source["channel"], incoming["channel"])
        self.assertGreaterEqual(datetime.fromisoformat(reply["sentAt"]).timestamp(), incoming["time"])
        self.assertEqual(reply["replyTo"], "archive-original")

    def test_same_owner_message_steers_daily_and_preserves_sent_receipt(self):
        self.start_receiving()
        run = self.dsh.execute
        sent = threading.Event()
        incoming = threading.Event()
        self.addCleanup(incoming.set)
        supplements = []

        def execute(session, messages, **kwargs):
            if messages[0]["id"] == "first":
                turn = kwargs["context"]["_deliveryId"]
                self.dsh.send(session, turn, "sent-first", messages[0], "已发出的部分")
                sent.set()
                self.assertTrue(incoming.wait(3))
                self.assertFalse(kwargs["cancel_event"].is_set())

                def admit(rows, _context):
                    supplements.extend(item["id"] for item in rows)
                    return "accepted"

                kwargs["context"]["_steer_pending"](admit)
                self.dsh.send(session, turn, "sent-steered", messages[0], "已按补充处理")
                return ""
            return run(session, messages, **kwargs)

        self.dsh.execute = execute
        self.receive(message("first"))
        self.assertTrue(sent.wait(3))
        self.assertFalse(self.receive(message("first"))["accepted"])
        self.receive(message("newest"))
        self.assertFalse(self.receive(message("newest"))["accepted"])
        self.receive({**message("other-account"), "peer": "another"})
        incoming.set()
        self.idle()
        self.assertEqual(supplements, ["newest"])
        self.assertEqual(self.status()["turns_since_handoff"], 3)
        self.assertEqual(self.messages.sent, [("first", "已发出的部分"), ("first", "已按补充处理"),
                                              ("other-account", "回复 other-account")])
        self.assertEqual([(item["id"], reply) for item, reply in self.library.archived],
                         [("first", "已发出的部分"), ("first", "已按补充处理"), ("newest", None),
                          ("other-account", "回复 other-account")])

    def test_think_reuses_session_and_syncs_direct_send_once_then_dream_resets_it(self):
        self.start_receiving()
        assistant = self.app.services.get("assistant")
        think_ready, owner_processed = threading.Event(), threading.Event()
        run = self.dsh.execute
        thoughts = []
        daily_internal = []

        def execute(session, messages, **kwargs):
            turn = kwargs["context"].get("_deliveryId")
            kind = kwargs["kind"]
            if kind == "think":
                thoughts.append(session)
                if len(thoughts) == 1:
                    origin = {key: messages[0][key] for key in ("channel", "peer")}
                    assistant.send_outbound(session, turn, "think-qq", origin, "思考对话的直发", kind="think")
                    think_ready.set()
                    if not owner_processed.wait(3) or kwargs["cancel_event"].is_set():
                        raise AssertionError("think 被日常消息打断或挡住了日常回复")
                elif len(thoughts) == 2:
                    assistant.message_session("think", session, turn, "to-daily", "内部结论")
                return ""
            if kind == "chat" and messages[0]["id"] in {"ask-one", "ask-two", "ask-three"}:
                assistant.message_session("daily", session, turn, turn, "请分析难题")
            if kind == "chat" and messages[0]["id"] == "while-thinking":
                self.assertIn("思考对话的直发", kwargs["context"]["thinkOutboundText"])
                owner_processed.set()
            if kind == "chat" and messages[0].get("event", {}).get("from") == "think":
                daily_internal.append((messages[0]["text"], kwargs["context"].get("thinkOutboundText")))
                return ""
            return run(session, messages, **kwargs)

        self.dsh.execute = execute
        self.receive(message("ask-one"))
        self.assertTrue(think_ready.wait(3))
        self.idle()
        self.assertCountEqual([entry[1] for entry in self.messages.sent], ["回复 ask-one", "思考对话的直发"])
        self.receive(message("while-thinking"))
        self.assertTrue(owner_processed.wait(3))
        self.idle()
        self.receive(message("ask-two"))
        self.wait_for(lambda: daily_internal)
        self.idle()
        self.assertEqual(daily_internal, [("内部结论", None)])
        self.assertEqual(thoughts, [thoughts[0]] * 2)
        self.call("/dream")
        self.idle()
        self.assertIsNone(self.status()["think_session_id"])
        self.receive(message("ask-three"))
        self.wait_for(lambda: len(thoughts) == 3)
        self.assertNotEqual(thoughts[0], thoughts[-1])

    def test_think_notifications_wait_for_owner_and_stay_pending_after_failure(self):
        self.start_receiving()
        assistant = self.app.services.get("assistant")
        original = self.dsh.execute
        seen = {}

        def execute(session, messages, **kwargs):
            turn = kwargs["context"]["_deliveryId"]
            source = messages[0]
            if kwargs["kind"] == "think":
                origin = {key: source[key] for key in ("channel", "peer")}
                assistant.send_outbound(session, turn, "think-direct", origin, "紧急 QQ 通知", kind="think")
                assistant.send_emergency_notification(session, turn, "think", "应急推送正文")
                assistant.message_session("think", session, turn, "think-brief", "请整理结论")
                return ""
            seen[source["text"]] = kwargs["context"].get("thinkOutboundText")
            if source["id"] == "ask":
                assistant.message_session("daily", session, turn, "to-think", "请确认")
            if source["id"] == "failed-owner":
                raise RuntimeError("模拟常规会话处理失败")
            if source.get("source") == "system":
                return ""
            return original(session, messages, **kwargs)

        self.dsh.execute = execute
        with patch.dict(os.environ, {"XIXI_NTFY_URL": "https://ntfy.example.invalid/topic"}):
            with patch("urllib.request.build_opener"):
                self.receive(message("ask"))
                self.wait_for(lambda: "请整理结论" in seen)
                self.idle()
        self.assertIsNone(seen["请整理结论"])
        for name in ("failed-owner", "following-owner", "later-owner"):
            self.receive(message(name))
            self.idle()
        self.assertIn("【QQ】紧急 QQ 通知", seen["failed-owner"])
        self.assertIn("【ntfy】应急推送正文", seen["failed-owner"])
        self.assertEqual(seen["following-owner"], seen["failed-owner"])
        self.assertIsNone(seen["later-owner"])

    def test_abnormal_restart_keeps_session_and_never_replays_inflight(self):
        self.start_receiving()
        self.receive(message("old"))
        self.idle()
        self.assertEqual(self.app.close(), [])
        database = self.data / "modules" / "assistant" / "assistant.sqlite3"
        heartbeat = time.time() - 8
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE meta SET data=? WHERE key='runtime'", (json.dumps({
                "started_at": heartbeat - 60, "last_alive_at": heartbeat, "stopped_at": None}),))
            db.execute("UPDATE messages SET status='started' WHERE message_id='old'")
        self.messages.puller = lambda stop, _start: [message("old", when=stop), message("after-crash", when=stop + 1)]
        self.open_app()
        self.idle()
        self.assertEqual(self.status()["state"], "running")
        self.assertEqual(self.history(), [("chat", ["old"]), ("startup_unread", ["after-crash"])])
        self.assertEqual(self.dsh.calls[-1][0], "session-1")
        window = self.dsh.calls[-1][4]["shutdown"]
        self.assertTrue(window["estimated"])
        self.assertEqual(window["stopped_at"], heartbeat)
        self.call("/stop")
        self.assertEqual(self.app.close(), [])
        self.open_app()
        self.assertEqual(self.status()["state"], "not_started")
        self.assertEqual(len(self.messages.windows), 2)

    def test_prompt_override_persists_and_is_applied_only_to_unread(self):
        class Request:
            def get_json(self):
                return {"text": "这次只附加给停机来信"}

        self.start_receiving()
        self.call("/stop")
        expected = self.call("/startup-prompt", "PUT", Request())
        old_service = self.app.services.get("assistant")
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        with self.assertRaises(PlatformError):
            old_service.status()
        self.assertEqual(self.status()["state"], "not_started")
        self.assertEqual(self.call("/startup-prompt", "GET"), expected)
        self.messages.puller = lambda _stop, start: [message("unread", when=start)]
        self.call("/start")
        self.idle()
        self.receive(message("ordinary"))
        self.idle()
        self.assertEqual(self.dsh.calls[0][3], expected["text"])
        self.assertEqual(self.dsh.calls[1][3], "")
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "xixi-assistant"]), 1)

    def test_reload_cancels_current_and_leaves_waiting_input_for_new_worker(self):
        self.start_receiving()
        entered, release = self.dsh.block("chat")
        self.addCleanup(release.set)
        self.receive(message("cancelled"))
        self.assertTrue(entered.wait(3))
        self.receive(message("pending"))
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.idle()
        self.assertEqual(self.history(), [("chat", ["cancelled"]), ("chat", ["pending"])])
        self.assertEqual(self.messages.sent, [("pending", "回复 pending")])
        self.assertEqual(self.status()["session_id"], "session-1")

    def test_interrupted_and_skipped_input_notice_waits_for_matching_real_owner_and_is_consumed(self):
        self.assertEqual(self.app.close(), [])
        persona = PersonaStore(self.root / "isolated-persona.sqlite3")
        self.addCleanup(persona.close)
        item = persona.injections.get("event.recovery")
        persona._set_injection({"id": item["id"], "expectedVersion": item["version"],
                               "body": "实际恢复 {restartSummary}{recoverySummary}\n{recoveryDetails}"})
        self.builtins["persona"] = provider("persona", persona)
        self.config["modules"]["persona"] = {"enabled": True, "config": {}}
        self.cfg.write_text(json.dumps(self.config), encoding="utf-8")
        self.open_app()
        self.start_receiving()
        entered, release = self.dsh.block("chat")
        self.addCleanup(release.set)
        self.receive(message("interrupted-source"))
        self.assertTrue(entered.wait(3))
        self.receive(message("explicitly-skipped"))
        assistant = self.app.services.get("assistant")
        self.assertEqual(assistant.skip_input({"channel": "test", "peer": "owner", "id": "explicitly-skipped"})["state"], "skipped")
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.idle()
        self.assertEqual(self.history(), [("chat", ["interrupted-source"])])
        self.assertEqual(self.messages.sent, [])

        self.app.services.get("assistant").publish_system_event({"kind": "notice", "channel": "test", "peer": "owner",
                                                                "id": "non-owner", "text": "此轮不是主人来信"})
        self.wait_for(lambda: len(self.dsh.calls) == 2)
        self.idle()
        self.assertNotIn("inputRecoveryText", self.dsh.calls[-1][4])
        self.receive({**message("other-owner"), "peer": "another"})
        self.idle()
        self.assertNotIn("inputRecoveryText", self.dsh.calls[-1][4])
        self.receive(message("matching-owner"))
        self.idle()
        prompt = self.dsh.calls[-1][4]["inputRecoveryText"]
        self.assertEqual(prompt.count("实际恢复"), 1)
        self.assertIn("interrupted-source", prompt)
        self.assertIn("explicitly-skipped", prompt)
        self.receive(message("following-owner"))
        self.idle()
        self.assertNotIn("inputRecoveryText", self.dsh.calls[-1][4])

    def test_reload_cancels_pull_and_releases_held_message_once(self):
        self.start_receiving()
        self.call("/stop")
        entered, cancelled = threading.Event(), threading.Event()

        def pull(_stop, _start):
            entered.set()
            if not self.messages.cancel_event.wait(7):
                raise RuntimeError("重载未取消正在运行的拉取")
            cancelled.set()
            raise RuntimeError("模拟取消拉取")

        self.messages.puller = pull
        self.call("/start")
        self.assertTrue(entered.wait(3))
        self.receive(message("held"))

        def resume(_stop, start):
            self.app.services.get("assistant")
            return [message("held", when=start)]

        self.messages.puller = resume
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.assertTrue(cancelled.is_set())
        self.idle()
        self.assertEqual(self.history(), [("chat", ["held"])])
        self.assertEqual(self.status()["startup_unread"]["state"], "empty")
        self.assertFalse(self.status()["startup_unread_retry_available"])

    def test_explicit_no_reply_is_visible_without_qq_send(self):
        self.start_receiving()
        def decide(session, messages, **kwargs):
            service = self.app.services.get("assistant")
            result = service.mark_no_reply(session, kwargs["context"]["_deliveryId"])
            self.assertEqual(result["status"], "no_reply")
            return ""
        self.dsh.execute = decide
        self.receive(message("ack"))
        self.idle()
        self.assertEqual(self.messages.sent, [])
        self.assertEqual(self.status()["last_delivery"]["state"], "no_reply")

    def test_plain_daily_output_is_silent(self):
        self.start_receiving()
        self.dsh.execute = lambda *a, **kw: "ordinary final text"
        self.receive(message("silent"))
        self.idle()
        self.assertEqual(self.messages.sent, [])
        self.assertEqual(self.status()["last_delivery"]["state"], "silent")

    def test_open_failure_reminds_only_next_matching_owner(self):
        self.assertEqual(self.app.close(), [])
        persona = PersonaStore(self.root / "isolated-persona.sqlite3")
        self.addCleanup(persona.close)
        self.builtins["persona"] = provider("persona", persona)
        self.config["modules"]["persona"] = {"enabled": True, "config": {}}
        self.cfg.write_text(json.dumps(self.config), encoding="utf-8")
        self.open_app()
        self.start_receiving()
        self.dsh.fail_next_open = True
        self.receive(message("lost"))
        self.idle()
        self.assertEqual(self.history(), [])
        for peer, expected in [("other", False), ("owner", True), ("owner", False)]:
            self.receive(dict(message("follow-" + str(len(self.history()))), peer=peer))
            self.idle()
            self.assertEqual("inputRecoveryText" in self.dsh.calls[-1][4], expected)

    def test_missing_current_session_fails_without_replacing_it(self):
        self.start_receiving()
        self.receive(message("first"))
        self.idle()
        self.dsh.sessions.clear()
        self.receive(message("same-session"))
        self.idle()
        self.assertEqual(self.status()["session_id"], "session-1")
        self.assertIn("当前会话不可打开", self.status()["last_error"]["message"])
        self.assertEqual(self.history(), [("chat", ["first"])])
        self.assertEqual(self.dsh.sessions, [])

    def test_automatic_idle_handoff_and_dream(self):
        self.app.manager.update_config("assistant", {"automaticHandoff": True, "handoffIdleSeconds": 1,
                                                      "handoffMinTurns": 1, "automaticDream": True, "dreamIdleSeconds": 1})
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        self.receive(message("first"))
        self.wait_for(lambda: self.status()["session_id"] == "session-3")
        self.idle()
        self.assertEqual(self.history(), [("chat", ["first"]), ("dream", [])])
        self.assertEqual(len(self.library.published), 1)

    def test_defaults_match_updated_handoff_and_dream_policy(self):
        sys.path.insert(0, str(ROOT))
        from plugins.assistant.plugin import DEFAULTS
        self.assertEqual(DEFAULTS["handoffIdleSeconds"], 1800)
        self.assertEqual(DEFAULTS["handoffMinTurns"], 50)
        self.assertAlmostEqual(DEFAULTS["handoffContextRatio"], 0.66)
        self.assertEqual(DEFAULTS["dreamIntervalSeconds"], 20 * 3600)
        self.assertEqual(DEFAULTS["dreamMaxMessages"], 0)
        self.assertEqual(DEFAULTS["ntfyUrlEnv"], "XIXI_NTFY_URL")
        self.assertEqual(DEFAULTS["ntfyTokenEnv"], "XIXI_NTFY_TOKEN")

    def test_automatic_handoff_triggers_on_context_ratio_without_reaching_50_turns(self):
        usage_ratio = {"value": 0.40}
        self.dsh.session_usage = lambda session: {"usedTokens": int(usage_ratio["value"] * 10000),
                                                  "contextWindow": 10000, "ratio": usage_ratio["value"]}
        self.app.manager.update_config("assistant", {"automaticHandoff": True, "handoffIdleSeconds": 1,
                                                      "handoffMinTurns": 50, "handoffContextRatio": 0.66,
                                                      "automaticDream": False})
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        self.receive(message("below-threshold"))
        self.idle()
        time.sleep(1.3)
        self.assertEqual(self.history(), [("chat", ["below-threshold"])])
        self.assertEqual(self.status()["session_id"], "session-1")
        self.assertAlmostEqual(self.status()["session_usage"]["ratio"], 0.40)

        usage_ratio["value"] = 0.66
        self.receive(message("hits-threshold"))
        self.wait_for(lambda: len(self.dsh.calls) >= 3)
        self.idle()
        self.assertEqual(self.history(), [("chat", ["below-threshold"]), ("chat", ["hits-threshold"]), ("handoff", [])])
        self.assertEqual(self.status()["session_id"], "session-2")
        self.assertIsNone(self.status()["session_usage"])

    def test_latest_usage_unavailable_clears_previous_ratio(self):
        self.start_receiving()
        self.dsh.session_usage = lambda _session: {"ratio": 0.9}
        self.receive(message("first"))
        self.idle()
        self.assertEqual(self.status()["session_usage"]["ratio"], 0.9)
        self.dsh.session_usage = lambda _session: None
        self.receive(message("second"))
        self.idle()
        self.assertIsNone(self.status()["session_usage"])

    def test_emergency_uses_core_destination_and_does_not_retry_unknown_delivery(self):
        from types import SimpleNamespace
        from plugins.dsh_bridge.plugin import DshService

        self.start_receiving()
        assistant = self.app.services.get("assistant")
        context = SimpleNamespace(services={"assistant": assistant}, data_dir=self.data)
        bridge = DshService(None, "dsh", "test-bridge-token", context, 3)
        original = self.dsh.execute
        results = []

        def execute(session, messages, **kwargs):
            request = {"sessionKind": "daily", "sessionId": session, "inputId": kwargs["context"]["_deliveryId"],
                       "requestId": "first-request", "tool": "notify_emergency", "args": {"text": "QQ 路径不可用"}}
            results.append(bridge.handle_tool(request))
            results.append(bridge.handle_tool({**request, "requestId": "duplicate-request"}))
            results.append(bridge.handle_tool({**request, "sessionKind": "dream"}))
            results.append(bridge.handle_tool({**request, "inputId": "wrong-input"}))
            return original(session, messages, **kwargs)

        self.dsh.execute = execute
        with patch.dict(os.environ, {"XIXI_NTFY_URL": "https://ntfy.example.invalid/topic",
                                     "XIXI_NTFY_TOKEN": "fixture"}):
            with patch("urllib.request.build_opener") as build:
                opener = build.return_value
                opener.open.side_effect = TimeoutError()
                self.receive(message("owner"))
                self.idle()
                opener.open.assert_called_once()
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://ntfy.example.invalid/topic")
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
                self.assertEqual(request.data.decode(), "QQ 路径不可用")
        self.assertEqual(results[0]["data"]["status"], "unknown")
        self.assertTrue(results[1]["data"]["duplicate"])
        self.assertFalse(results[2]["ok"])
        self.assertFalse(results[3]["ok"])

    def test_ntfy_token_does_not_use_http(self):
        self.start_receiving()
        self.receive(message("before"))
        self.idle()

        def fail(*_args, **_kwargs):
            raise RuntimeError("fixture")

        self.dsh.execute = fail
        with patch.dict(os.environ, {"XIXI_NTFY_URL": "http://ntfy.example.invalid/topic",
                                     "XIXI_NTFY_TOKEN": "fixture"}):
            with patch("urllib.request.build_opener") as opener:
                self.call("/dream")
                self.idle()
                opener.assert_not_called()
        self.assertIn("HTTPS", self.status()["last_ntfy_error"]["message"])

    def test_idle_review_reuses_daily_once_and_yields_to_owner(self):
        self.start_receiving()
        self.receive(message("before-review"))
        self.idle()
        assistant = self.app.services.get("assistant")
        snap = assistant.activity_snapshot()
        entered, release = self.dsh.block("review")
        self.addCleanup(release.set)
        event = dict(snap["last_owner_origin"], id="idle-1", kind="idle_tick", target="think",
                     time=time.time(), text="", ownerContactAt=snap["last_owner_message_at"],
                     lastDreamAt=snap["last_dream_at"], event={})
        self.assertTrue(assistant.enqueue_event(event)["accepted"])
        self.assertTrue(entered.wait(3))
        self.assertTrue(assistant.enqueue_event(event)["duplicate"])
        self.assertEqual(assistant.activity_snapshot()["last_owner_message_at"], event["ownerContactAt"])
        self.receive(message("after-review"))
        self.wait_for(lambda: len(self.messages.sent) == 2)
        self.idle()
        reviews = [call for call in self.dsh.calls if call[1] == "review"]
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0][0], self.status()["session_id"])
        self.assertIn("闲时回看", reviews[0][3])
        self.assertFalse(release.is_set())

    def test_dream_cannot_publish_partial_message_or_skip_page(self):
        self.start_receiving()
        self.receive(message("long-message", text="原"*13000))
        self.idle()
        original = self.dsh.execute
        def incomplete(session, messages, **options):
            if options["kind"] != "dream":
                return original(session, messages, **options)
            page = self.dsh.read_dream(session)
            self.assertTrue(page["next"])
            with self.assertRaises(ValueError):
                self.dsh.read_dream(session, 1, 0)
            return json.dumps(dict(diary=dict(body="unfinished"), memories=[], handoff="stop"))
        self.dsh.execute = incomplete
        self.call("/dream")
        self.idle()
        self.assertFalse(self.library.published)
        self.assertIsNone(self.status()["last_dream_at"])
        self.dsh.execute = original
        self.call("/dream")
        self.idle()
        self.assertEqual(len(self.library.published), 1)

    def test_dream_paginates_today_without_injecting_dialogue(self):
        self.app.manager.update_config("assistant", {"maxBatchMessages": 12, "automaticDream": False,
                                                      "automaticHandoff": False})
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        base = datetime.now(self.library.timezone)
        for index in range(60):
            self.receive(message(f"msg-{index:02d}", when=base.timestamp(), text="长"*13000))
        self.idle()
        self.call("/dream")
        self.idle()
        dream_call = next(call for call in self.dsh.calls if call[1] == "dream")
        self.assertEqual(dream_call[4]["day"], base.date().isoformat())
        self.assertEqual(dream_call[2], [])
        self.assertNotIn("sourceMessages", dream_call[4])
        pages = self.dsh.dream_pages
        self.assertGreater(len(pages), 5)
        self.assertTrue(all(sum(len(i["text"]) for i in p["items"]) <= 12000 for p in pages))
        self.assertEqual(sum(len(i["text"]) for p in pages for i in p["items"] if i["id"] == "archive-msg-00"), 13000)
        with self.assertRaises(PlatformError):
            self.dsh.read_dream(dream_call[0])
        self.assertEqual(len(self.library.published), 1)
        self.assertEqual(len(self.library.published[0][2]), 60 + len(self.messages.sent))
        with self.assertRaises(PlatformError) as second:
            self.call("/dream")
        self.assertEqual(second.exception.code, "dream_interval")

    def test_failed_dream_sends_ntfy_stops_auto_loop_and_allows_immediate_manual_retry(self):
        received = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def read(self, _limit=-1):
                return b'{"id":"msg-1","event":"message"}'

        def fake_urlopen(request, timeout=None):
            received.append({
                "url": request.full_url,
                "method": request.get_method(),
                "auth": request.get_header("Authorization"),
                "title": request.get_header("Title"),
                "priority": request.get_header("Priority"),
                "body": request.data.decode("utf-8"),
                "timeout": timeout,
            })
            return FakeResponse()

        env = patch.dict(os.environ, {
            "XIXI_NTFY_URL": "https://ntfy.example.invalid/xixi-alerts",
            "XIXI_NTFY_TOKEN": "synthetic-ntfy-secret-token",
        })
        env.start()
        self.addCleanup(env.stop)
        from types import SimpleNamespace
        opener = patch("urllib.request.build_opener", return_value=SimpleNamespace(open=fake_urlopen))
        opener.start()
        self.addCleanup(opener.stop)

        self.app.manager.update_config("assistant", {"automaticDream": True, "dreamIdleSeconds": 1,
                                                      "automaticHandoff": False})
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()

        execute = self.dsh.execute
        fail = {"dream": True}
        dream_attempts = []

        def flaky(session, messages, **kwargs):
            if kwargs["kind"] == "dream":
                dream_attempts.append(len(messages))
                if fail["dream"]:
                    raise RuntimeError("模拟做梦崩溃")
            return execute(session, messages, **kwargs)

        self.dsh.execute = flaky
        self.receive(message("need-dream"))
        self.wait_for(lambda: len(received) == 1)
        self.idle()
        self.assertEqual(len(dream_attempts), 1)
        self.assertEqual(self.status()["last_error"]["operation"], "dream")
        self.assertIsNone(self.status()["last_dream_at"])
        self.assertIsNone(self.status()["last_ntfy_error"])
        self.assertEqual(received[0]["url"], "https://ntfy.example.invalid/xixi-alerts")
        self.assertEqual(received[0]["method"], "POST")
        self.assertEqual(received[0]["auth"], "Bearer synthetic-ntfy-secret-token")
        self.assertEqual(received[0]["title"], "XiaoxiCore Dream Failed")
        self.assertEqual(received[0]["priority"], "high")
        self.assertIn("助手做梦失败", received[0]["body"])
        self.assertIn("模拟做梦崩溃", received[0]["body"])

        # Automatic scheduler must not retry the failed batch in a loop.
        time.sleep(1.3)
        self.assertEqual(len(dream_attempts), 1)

        # Manual retry must be allowed immediately without hitting 12h cooldown.
        fail["dream"] = False
        self.call("/dream")
        self.idle()
        self.assertEqual(len(dream_attempts), 2)
        self.assertEqual(len(self.library.published), 1)
        self.assertIsNotNone(self.status()["last_dream_at"])

    def test_library_can_be_disabled_while_assistant_replies(self):
        self.start_receiving()
        self.assertEqual(self.app.manager.stop("library")["state"], "stopped")
        self.receive(message("ordinary"))
        self.idle()
        self.assertEqual(self.messages.sent, [("ordinary", "回复 ordinary")])
        self.assertEqual(self.status()["state"], "running")
        self.assertEqual(self.status()["last_archive_error"]["operation"], "archive_chat")
        # Restart while offline, then reconnect with the provider back online.
        self.call("/stop")
        self.call("/start")
        self.idle()
        self.assertEqual(self.app.manager.start("library")["state"], "running")
        assistant = self.app.services.get("assistant")
        assistant.channel_link(False, time.time())
        assistant.channel_link(True, time.time())
        self.idle()
        self.assertEqual(self.messages.sent, [("ordinary", "回复 ordinary")])
        self.receive(message("archived"))
        self.idle()
        self.assertEqual([entry[0]["id"] for entry in self.library.archived], ["ordinary", "archived"])

    def test_daily_handoff_counts_owner_messages_only(self):
        self.app.manager.update_config("assistant", {
            "automaticHandoff": True, "automaticDream": False,
            "handoffIdleSeconds": 1, "handoffMinTurns": 3, "handoffContextRatio": 0.99,
        })
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        assistant = self.app.services.get("assistant")
        self.receive(message("owner-1"))
        self.idle()
        self.assertEqual(self.status()["turns_since_handoff"], 1)
        # System/internal events to daily must not count toward owner message turns.
        for idx in range(3):
            assistant.enqueue_event({
                "id": f"internal-daily-{idx}", "channel": "onebot:synthetic-bot", "peer": "synthetic-owner",
                "kind": "internal", "target": "daily", "time": time.time(),
                "text": f"思考交回 {idx}", "event": {"from": "think", "sessionId": "think-1"},
            })
        self.idle()
        self.assertEqual(self.status()["turns_since_handoff"], 1)
        self.assertEqual(self.status()["session_id"], "session-1")
        # Two more owner messages reach 3 and trigger idle handoff.
        self.receive(message("owner-2"))
        self.receive(message("owner-3"))
        self.idle()
        self.wait_for(lambda: self.status()["session_id"] == "session-2")
        self.assertEqual(self.status()["turns_since_handoff"], 0)

    def test_think_idle_handoff_triggers_on_incoming_turns_or_context_ratio(self):
        self.app.manager.update_config("assistant", {
            "automaticHandoff": True, "automaticDream": False,
            "handoffIdleSeconds": 1, "handoffMinTurns": 50, "handoffContextRatio": 0.99,
            "thinkHandoffMinTurns": 2, "thinkHandoffContextRatio": 0.80,
        })
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        assistant = self.app.services.get("assistant")
        self.receive(message("seed-origin"))
        self.idle()
        # 1. Trigger by incoming message count (2 incoming messages to think).
        for idx in range(2):
            assistant.enqueue_event({
                "id": f"think-in-{idx}", "channel": "onebot:synthetic-bot", "peer": "synthetic-owner",
                "kind": "internal", "target": "think", "time": time.time(),
                "text": f"转交问题 {idx}", "event": {"from": "daily", "sessionId": "session-1"},
            })
        self.wait_for(lambda: self.status()["think_session_id"] is None and self.status()["think_turns_since_handoff"] == 0
                      and any(call[1] == "think" for call in self.dsh.calls))
        first_think_session = next(call[0] for call in self.dsh.calls if call[1] == "think")

        # 2. Trigger by context ratio (>= 0.80) with only 1 incoming message.
        self.dsh.session_usage = lambda sid: (
            {"usedTokens": 100, "contextWindow": 1000, "ratio": 0.10} if sid == "session-1"
            else {"usedTokens": 850, "contextWindow": 1000, "ratio": 0.85}
        )
        assistant.enqueue_event({
            "id": "think-ratio-1", "channel": "onebot:synthetic-bot", "peer": "synthetic-owner",
            "kind": "internal", "target": "think", "time": time.time(),
            "text": "重型分析", "event": {"from": "daily", "sessionId": "session-1"},
        })
        self.wait_for(lambda: any(call[0] != first_think_session and call[1] == "think" for call in self.dsh.calls))
        self.wait_for(lambda: self.status()["think_session_id"] is None)
        self.assertEqual(self.status()["think_turns_since_handoff"], 0)
        self.assertIsNone(self.status()["think_session_usage"])

    def test_manual_think_handoff_waits_for_idle_and_keeps_daily_session(self):
        self.start_receiving()
        self.receive(message("seed-daily"))
        self.idle()
        with self.assertRaises(PlatformError) as missing:
            self.call("/think-handoff")
        self.assertEqual(missing.exception.code, "assistant_no_think_session")
        daily = self.status()["session_id"]
        assistant = self.app.services.get("assistant")

        def think_input(input_id):
            assistant.enqueue_event({
                "id": input_id, "channel": "test", "peer": "owner", "kind": "internal",
                "target": "think", "time": time.time(), "text": "待分析的问题", "event": {"from": "daily"},
            })

        entered, release = self.dsh.block("think", wait_for_release=True)
        self.addCleanup(release.set)
        think_input("active-think")
        self.assertTrue(entered.wait(2))
        original_think = self.status()["think_session_id"]
        think_input("queued-think")
        self.assertEqual(self.status()["think_queue_depth"], 1)
        with self.assertRaises(PlatformError) as busy:
            self.call("/think-handoff")
        self.assertEqual(busy.exception.code, "assistant_think_busy")
        self.assertEqual(self.status()["think_session_id"], original_think)
        release.set()
        self.wait_for(lambda: self.status()["think_turns_since_handoff"] == 2)

        status = self.call("/think-handoff")
        self.assertEqual(status["session_id"], daily)
        self.assertEqual(status["turns_since_handoff"], 1)
        self.assertIsNone(status["think_session_id"])
        self.assertIsNone(status["think_session_usage"])
        self.assertEqual(status["think_turns_since_handoff"], 0)
        self.assertEqual(len(self.dsh.sessions), 2)
        think_input("next-think")
        self.wait_for(lambda: self.status()["think_turns_since_handoff"] == 1)
        self.assertNotEqual(self.status()["think_session_id"], original_think)
        self.assertEqual(self.status()["session_id"], daily)

    def test_dream_reset_does_not_count_a_pending_think_turn_in_the_next_session(self):
        self.start_receiving()
        self.receive(message("owner-before-dream"))
        self.idle()
        entered, release = self.dsh.block("think", wait_for_release=True)
        self.addCleanup(release.set)
        self.app.services.get("assistant").enqueue_event({
            "id": "think-during-dream", "channel": "test", "peer": "owner", "kind": "internal",
            "target": "think", "time": time.time(), "text": "待分析的问题", "event": {"from": "daily"},
        })
        self.assertTrue(entered.wait(2))
        self.call("/dream")
        self.wait_for(lambda: self.status()["activity"] == "dream")
        release.set()
        self.idle()
        self.assertIsNotNone(self.status()["last_dream_at"])
        self.assertIsNone(self.status()["think_session_id"])
        self.assertFalse(self.status()["think_running"])
        self.assertEqual(self.status()["think_turns_since_handoff"], 0)
        self.assertIsNone(self.status()["think_session_usage"])

    def test_owner_idle_ignores_internal_messages_and_defers_idle_tick_when_dream_due(self):
        self.app.manager.update_config("assistant", {"automaticDream": True, "dreamIdleSeconds": 2, "automaticHandoff": False})
        self.app.manager.reload("assistant")
        self.start_receiving()
        assistant = self.app.services.get("assistant")
        # Pause dream execution momentarily to verify idle_tick is deferred once dream is due.
        entered, release = self.dsh.block("dream")
        self.addCleanup(release.set)
        past = time.time() - 10
        self.receive(message("owner-sleep", when=past))
        # Internal message from think must not reset owner idle timer or block dream.
        assistant.enqueue_event({
            "id": "internal-from-think", "channel": "test", "peer": "owner", "kind": "internal",
            "target": "daily", "time": time.time(), "text": "内部结论", "event": {"from": "think"},
        })
        self.assertTrue(entered.wait(4))
        snap = assistant.activity_snapshot()
        idle_res = assistant.enqueue_event({
            "id": "idle-blocked-by-dream", "channel": "test", "peer": "owner", "kind": "idle_tick",
            "target": "think", "time": time.time(), "text": "",
            "ownerContactAt": snap["last_owner_message_at"], "lastDreamAt": snap["last_dream_at"],
            "event": {"now": "2026-12-10T08:15:00+08:00", "sinceOwnerContact": "240 分钟",
                      "unrepliedCount": 0, "lastOutboundNote": ""},
        })
        self.assertTrue(idle_res.get("deferred"))
        release.set()
        self.wait_for(lambda: self.status()["last_dream_at"] is not None)
        self.idle()

    def test_dream_interrupts_active_background_and_keeps_queued_work(self):
        self.start_receiving()
        self.receive(message("owner-before-interrupt"))
        self.idle()
        think_entered, think_release = self.dsh.block("think")
        dream_entered, dream_release = self.dsh.block("dream")
        work_entered, work_cancelled, work_release = (threading.Event() for _ in range(3))
        for release in (think_release, dream_release, work_release):
            self.addCleanup(release.set)

        def run_work(frozen, *, cancel_event):
            if frozen["objective"] == "active":
                work_entered.set()
                if not cancel_event.wait(4):
                    raise RuntimeError("测试未收到中断信号")
                work_cancelled.set()
                if not work_release.wait(4):
                    raise RuntimeError("测试未放行中断确认")
                raise PlatformError("dsh_interrupted", "模拟确认中断", 409)
            return "queued work completed"

        self.dsh.freeze_work = lambda task_id, work: {
            "specification": {"id": "work-" + task_id}, "objective": work["objective"]
        }
        self.dsh.run_background_work = run_work
        assistant = self.app.services.get("assistant")
        origin = {"kind": "think", "sessionId": "test-think", "channel": "test", "peer": "owner"}
        active = assistant.submit_background_task({"objective": "active"}, request_id="active", origin=origin)
        self.assertTrue(work_entered.wait(2))
        queued = assistant.submit_background_task({"objective": "queued"}, request_id="queued", origin=origin)
        assistant.enqueue_event({
            "id": "think-first", "channel": "test", "peer": "owner", "kind": "internal",
            "target": "think", "time": time.time(), "text": "第一件思考", "event": {"from": "daily"},
        })
        self.assertTrue(think_entered.wait(2))
        assistant.enqueue_event({
            "id": "think-second", "channel": "test", "peer": "owner", "kind": "internal",
            "target": "think", "time": time.time(), "text": "排队中的普通思考", "event": {"from": "daily"},
        })
        self.call("/dream")
        self.assertTrue(work_cancelled.wait(2))
        self.assertFalse(dream_entered.is_set())
        self.wait_for(lambda: not self.status()["think_running"])
        work_release.set()
        self.assertTrue(dream_entered.wait(3))
        self.assertEqual(assistant.task_status(active["id"])["state"], "stopped")
        self.assertEqual(assistant.task_status(queued["id"])["state"], "queued")
        self.assertNotIn(("think", ["think-second"]), self.history())
        dream_context = next(context for _, kind, _, _, context in self.dsh.calls if kind == "dream")
        self.assertEqual(dream_context["sleepInterruption"]["work"]["id"], active["id"])

        dream_release.set()
        self.idle()
        self.assertIsNotNone(self.status()["last_dream_at"])
        self.wait_for(lambda: assistant.task_status(queued["id"])["state"] == "completed")
        self.wait_for(lambda: ("think", ["think-second"]) in self.history())

    def test_dream_does_not_begin_if_background_cancellation_is_unconfirmed(self):
        self.start_receiving()
        self.receive(message("owner-before-dream"))
        self.idle()
        entered = threading.Event()
        original = self.dsh.execute

        def execute(session, messages, **kwargs):
            if kwargs["kind"] == "think":
                entered.set()
                if not kwargs["cancel_event"].wait(3):
                    raise RuntimeError("测试未收到中断信号")
                raise PlatformError("dsh_unreachable", "模拟中断回执丢失", 502)
            return original(session, messages, **kwargs)

        self.dsh.execute = execute
        self.app.services.get("assistant").enqueue_event({
            "id": "unconfirmed-think", "channel": "test", "peer": "owner", "kind": "internal",
            "target": "think", "time": time.time(), "text": "尚在执行", "event": {"from": "daily"},
        })
        self.assertTrue(entered.wait(2))
        self.call("/dream")
        self.idle()
        self.assertIsNone(self.status()["last_dream_at"])
        self.assertNotIn(("dream", []), self.history())
        self.assertIn("中断结果待核实", self.status()["last_error"]["message"])

    def test_owner_debounce_merges_rapid_messages_and_normalizes_cr(self):
        self.app.manager.update_config("assistant", {"maxBatchMessages": 12, "automaticDream": False,
                                                     "automaticHandoff": False, "ownerDebounceSeconds": 1.2})
        self.assertEqual(self.app.manager.reload("assistant")["state"], "running")
        self.start_receiving()
        self.receive(message("img-1", text="", attachments=[{"type": "image", "data": {"file": "a.png"}}]))
        time.sleep(0.45)
        self.receive(message("txt-2", text="第一句\r第二句\r\n第三句"))
        self.idle()
        chat_calls = [msgs for _, kind, msgs, _, _ in self.dsh.calls if kind == "chat"]
        self.assertEqual(len(chat_calls), 1)
        self.assertEqual([m["id"] for m in chat_calls[0]], ["img-1", "txt-2"])
        self.assertEqual(chat_calls[0][1]["text"], "第一句\n第二句\n第三句")


if __name__ == "__main__":
    unittest.main()
