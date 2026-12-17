"""Regression cases for archive gaps, idle cycles, steering and media."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock
from datetime import timezone
from types import SimpleNamespace
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "packages/xixi-core")]
from plugins.assistant.state import Store
from plugins.assistant.plugin import Plugin as Assistant
from plugins.autonomy.plugin import Plugin as Autonomy
from plugins.dsh_bridge.plugin import DshService
from plugins.library.service import LibraryService
from plugins.message_bridge.media import _stage_zip
from xixi_core.library_v04 import LibraryV04


class Regression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "assistant.db")
        self.addCleanup(self.store.close)

    def receive(self, i):
        self.store.enqueue(dict(id=str(i), channel="qq", peer="owner", time=i, text="test"), hold=False)

    def test_archive_gap_survives_dream_and_restart(self):
        s = self.store
        s.update(dream_cursor=1)
        for i in range(1, 5):
            self.receive(i)
            refs = {3: ("in3", None), 4: ("in4", None)}
            s.finish_batch([i], "completed", None, {i: refs[i]} if i in refs else {}, executed=True)
        s.reserve_delivery("req", "turn", "session", 3, dict(channel="qq", peer="owner"), "ok")
        s.settle_delivery("req", "sent", "receipt", 5)
        z = timezone.utc
        day, end, refs = s.dream_material(z, automatic=True)
        self.assertEqual(refs, ("in3", "in4"))
        s.start_dream(z, day, end)
        s.finish_dream(z, day, end, 10, covered=refs)
        s = Store(self.root / "assistant.db")
        self.addCleanup(s.close)
        self.assertEqual([o for o, _ in s.pending_archives()], [2, 3])
        s.finish_archive_repair(2, "in2")
        s.link_delivery("req", 3, "in3", "out3")
        s.finish_archive_repair(3, "in3")
        self.assertFalse(s.pending_archives())
        self.assertEqual(s.dream_material(z, automatic=True)[2], ("in2", "out3"))

    def test_contact_during_dream_opens_idle_cycle(self):
        a = Assistant()
        a._store = self.store
        a._state = "running"
        idle = Autonomy()
        idle._config = dict(idleEnabled=True, firstIdleSeconds=1800, idleIntervalSeconds=1800, wakeupMaxPending=10)
        idle._store = Mock(get=lambda k, default=None: default)
        z = timezone.utc
        s = self.store
        self.receive(1)
        s.finish_batch([1], "completed", None, {1: ("in1", None)}, executed=True)
        s.start_dream(z, "1970-01-01", 1)
        self.receive(100)
        s.finish_dream(z, "1970-01-01", 1, 110, covered=["in1"])
        self.assertTrue(s.has_queued_owner())
        s.finish_batch([2], "completed", None, {2: ("in2", None)}, executed=True)
        state = idle._idle_state(a.activity_snapshot(), 1900)
        self.assertFalse(state["sleeping"])
        self.assertEqual(state["nextIdleAt"], 1900)
        s.finish_dream(z, "1970-01-02", 2, 86400, covered=["in2"])
        self.assertTrue(idle._idle_state(a.activity_snapshot(), 86401)["sleeping"])

    def test_steer_only_commits_delivered_memory(self):
        db = LibraryV04(self.root / "library.db", encoder=lambda texts: [[1., 0.] for _ in texts])
        self.addCleanup(db.close)
        lib = LibraryService(db, timezone.utc)
        self.addCleanup(lib.policy.close)
        services = {"assistant": Mock(), "library": lib}
        ctx = SimpleNamespace(services=SimpleNamespace(get=services.get), config={}, data_dir=self.root)
        bridge = DshService(None, "dsh", "test", ctx, 3)
        db.write(dict(category="兴趣", body="ramen123"), "ramen")
        db.run_vector_jobs()
        msg = dict(id="m", text="dinner", time=1, channel="qq", peer="owner")
        for status in ("deferred", "accepted"):
            state = dict(id=status, kind="daily", generation=1)
            bridge._request = Mock(return_value=dict(status=status))
            self.assertEqual(bridge._steer(status, "parent", state, [msg], {}), status)
            self.assertIn("ramen123", bridge._request.call_args.args[1]["presentationText"])
            self.assertEqual(bool(lib.review_references(status + ":1")), status == "accepted")
            actual = bridge._turn_envelope(state, [msg], "chat", "", {})
            self.assertEqual("ramen123" in actual["presentationText"], status == "deferred")

    def test_zip_collision_with_numbered_file(self):
        files = []
        for i, name in enumerate(("a.txt", "a.txt", "a-2.txt", "A-2.TXT")):
            p = self.root / str(i) / name
            p.parent.mkdir()
            p.write_text(str(i))
            files.append(p)
        path, _, _ = _stage_zip(files, "bundle.zip", self.root)
        with ZipFile(path) as z:
            self.assertEqual(len({n.casefold() for n in z.namelist()}), 4)
            self.assertEqual([z.read(n) for n in z.namelist()], [b"0", b"1", b"2", b"3"])
