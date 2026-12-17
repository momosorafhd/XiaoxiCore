"""Local-only regression cases for the December reliability changes."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/xixi-core")]
from plugins.assistant.plugin import Plugin, DEFAULTS
from plugins.assistant.state import Store
from plugins.dsh_bridge.plugin import DshService
from xixi_core.platform.errors import PlatformError


class Regression(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "assistant.db"
        self.plugin = Plugin()
        self.plugin._store = self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.origin = {"peer":"owner", "channel":"local"}

    def test_durable_gap(self):
        self.store.update(runtime={"stopped_at":100})
        for now in [130,135,140]:
            store = Store(self.path)
            window, _ = store.begin(now)
            self.assertEqual(window["stopped_at"], 100)
            store.db.close()
        row = dict(self.origin, id="m", time=120, text="x")
        self.store.enqueue(row, hold=True)
        self.store.finish_pull([row], window, error="gap", failures={"secondary":"incomplete"})
        self.assertEqual(self.store.get("failed_window")["accounts"], ["secondary"])
        window, _ = self.store.begin(155)
        self.assertEqual(window["default_start"],140)
        self.assertEqual(window["account_starts"], {"secondary":100})
        self.store.finish_pull([row], window)
        self.assertEqual(self.store.queued(),1)
        self.assertIsNone(self.store.get("failed_window"))

    def test_history_gap_separate_from_retryable_failure(self):
        self.store.update(runtime={"stopped_at":100})
        window, _ = self.store.begin(150)
        gap = dict(stopped_at=100, started_at=125, accounts=["main"], history_gap=True)
        self.store.finish_pull([], window, error="timeout", failures={"secondary":"timeout"}, gaps=[gap])
        window, _ = self.store.begin(160)
        self.assertEqual(window["default_start"], 150)
        self.assertEqual(window["account_starts"], {"secondary":100})
        self.store.finish_pull([], window)
        self.assertIsNone(self.store.get("failed_window"))
        self.assertEqual(self.store.get("history_gaps"), [gap])
        self.store.finish_pull([], gap, retry=True, error="timeout")
        self.store.update(startup_unread={"state":"pulling", "window":gap})
        self.assertEqual(self.store.begin(170)[0]["stopped_at"], 160)
        self.store.finish_pull([], gap, retry=True, gaps=[gap])
        self.assertEqual(self.store.get("startup_unread")["state"], "partial")
        self.store.finish_pull([], gap, retry=True)
        self.assertEqual(self.store.get("history_gaps"), [])

    def test_silent_and_batch_repair(self):
        for i in range(1,8):
            self.store.enqueue(dict(self.origin, time=i, id=str(i), text="test"), hold=False)
        self.store.finish_batch([1,2,3,4], "completed", "reply", {}, executed=True)
        self.store.finish_batch([5,6,7], "completed", None, {}, executed=True)
        self.store.update(dream_cursor=1)
        self.store.reserve_delivery("req","turn","s",4,self.origin,"reply")
        self.store.settle_delivery("req","sent","receipt",10)
        library = Mock()
        library.archive_chat.side_effect = lambda m, reply, **kw: {"input":{"recordId":"a"+m["id"]},
            "reply":{"recordId":"reply"} if reply else None}
        self.plugin._service = Mock(return_value=library)
        for order, msg in self.store.pending_archives():
            refs = self.plugin._archive([order],[msg])[order]
            self.store.finish_archive_repair(order, refs[0])
        self.assertEqual(library.archive_chat.call_count,6)
        self.assertEqual(self.store.pending_archives(),[])
        self.store.enqueue(dict(self.origin, time=8, id="8", text="missing"), hold=False)
        self.store.finish_batch([8], "completed", None, {}, executed=True)
        self.assertEqual(self.store.pending_archives()[0][0],8)
        self.store.finish_archive_repair(8, None)
        self.assertEqual(self.store.pending_archives(),[])
        self.assertIsNone(self.store.db.execute("SELECT input_ref FROM messages WHERE order_no=1").fetchone()[0])

    def test_reload_during_repair_and_real_failure(self):
        for i in range(1, 4):
            self.store.enqueue(dict(self.origin, time=i, id=str(i), text="test"), hold=False)
        self.store.finish_batch([1, 2, 3], "completed", None, {}, executed=True)
        library, bridge = Mock(), Mock()
        bridge.pull_unread.return_value = []
        library.archive_chat.side_effect = [
            {"input": {"recordId": "ref-1"}},
            PlatformError("service_unavailable", "reload", 503),
            OSError("storage failure"),
            {"input": {"recordId": "ref-3"}},
        ]
        self.plugin._context = Mock()
        self.plugin._service = {"library": library, "message_bridge": bridge}.__getitem__
        def pull():
            self.plugin._pull_unread({"stopped_at": 1, "started_at": 4}, False)
        pull()
        self.assertEqual([n for n, _ in self.store.pending_archives()], [2, 3])
        pull()
        self.assertIn("storage failure", self.plugin._last_archive_error["message"])
        self.assertEqual(self.store.pending_archives(), [])
        pull()
        self.assertEqual(library.archive_chat.call_count, 4)
        self.assertEqual(bridge.pull_unread.call_count, 3)

    def test_text_and_media_disconnect_have_same_status(self):
        bridge = Mock()
        bridge.validate_image.return_value = {"displayName": "test.png"}
        self.plugin._service = Mock(return_value=bridge)
        for code, expected in [("onebot_disconnected", "failed"), ("onebot_receipt_lost", "unknown")]:
            for kind in ("text", "image"):
                turn = code + kind
                self.plugin._delivery = ("s", turn, 1, self.origin)
                bridge.send.side_effect = bridge.send_image.side_effect = PlatformError(code, "test", 503)
                for _ in range(2):
                    if kind == "text":
                        result = self.plugin.send_outbound("s", turn, turn, self.origin, "hello")
                    else:
                        result = self.plugin.send_outbound_media("s", turn, turn, self.origin, "image", path="x")
                    self.assertEqual(result["status"], expected)
        self.assertEqual(bridge.send.call_count, 2)
        self.assertEqual(bridge.send_image.call_count, 2)

    def test_disconnect_after_write(self):
        from plugins.message_bridge.transport import ReverseTransport
        from concurrent.futures import Future
        import queue, threading, time
        transport = object.__new__(ReverseTransport)
        transport.commands, transport.lock = queue.Queue(), threading.Lock()
        transport.connected, transport.stopping = threading.Event(), threading.Event()
        transport.connected.set()
        pending, waiting = Future(), Future()
        for future in (pending, waiting):
            transport.commands.put((future, "upload_private_file", {}, time.monotonic()+10))
        ws = Mock()
        ws.send.side_effect = [None, ConnectionResetError()]
        with self.assertRaises(ConnectionResetError):
            transport._serve(ws)
        self.assertEqual(pending.exception().code, "onebot_receipt_lost")
        self.assertEqual(waiting.exception().code, "onebot_disconnected")

    def test_media_receipts(self):
        bridge = Mock()
        bridge.validate_files.return_value = dict(displayName="x",bundled=False)
        self.plugin._service = Mock(return_value=bridge)
        self.plugin._work = Mock()
        self.plugin._work.active_origin.return_value = self.origin
        for i, (code, status) in enumerate([("onebot_receipt_lost","unknown"),("onebot_rejected","failed"),(None,"sent")]):
            bridge.send_file.side_effect = PlatformError(code,"fixture",502) if code else None
            bridge.send_file.return_value = {"id":"receipt"}
            for _ in range(2):
                result = self.plugin.send_outbound_media("work",str(i),str(i),None,"file",paths=["x"],kind="work")
                self.assertEqual(result["status"],status)
        self.assertEqual(bridge.send_file.call_count,3)
        rows = self.store.unsynced_think_notifications()
        self.assertEqual(len(rows),1)
        self.assertIn("后台已发送",self.plugin._think_outbound_context(rows))

    def test_account_specific_start_and_partial_results(self):
        from plugins.message_bridge.plugin import Plugin as MessageBridge
        bridge = MessageBridge()
        bridge.config, bridge.owner_ids, bridge.transport = {"botId":"3"}, ["1","2"], Mock()
        bridge.transport.stopping.is_set.return_value = False
        with patch("plugins.message_bridge.plugin.collect", return_value=[]) as collect:
            self.assertEqual(bridge.pull_unread(100,200,default_start=150,account_starts={"2":100}), [])
            self.assertEqual([(c.args[2], c.args[3]) for c in collect.call_args_list], [("1",150),("2",100)])

    def test_priority(self):
        p = self.plugin
        p._state, p._config, p._heartbeat = "running", DEFAULTS, Mock()
        p._requested, p._prioritize_owner = "handoff", True
        self.store.enqueue(dict(self.origin,source="internal",time=1,id="i"),hold=False)
        self.assertEqual(p._next_work()[0],"handoff")
        p._requested, p._prioritize_owner = "handoff", True
        self.store.enqueue(dict(self.origin,time=2,id="o",text="owner"),hold=False)
        self.assertEqual(p._next_work()[1][1][0]["id"],"o")
        self.assertEqual(p._requested,"handoff")

    def test_startup_health(self):
        service = object.__new__(DshService)
        service.mode, service.runtime = "dsh", Mock()
        ready = {"connectionMode":"existing-dsh"}
        service.runtime.request.side_effect = [URLError(ConnectionRefusedError()),ready]
        with patch("time.sleep") as sleep:
            self.assertEqual(service.startup_health(),ready)
            sleep.assert_called_once()
        for reason in (ValueError(), URLError(ConnectionRefusedError())):
            service.runtime.request.side_effect = reason
            with self.assertRaises(PlatformError):
                service.startup_health(.01)
