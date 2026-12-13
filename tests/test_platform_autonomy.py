"""Regression tests for the idle schedule and durable wakeups."""
from datetime import datetime
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages" / "xixi-core"), str(ROOT)]

from plugins.autonomy.plugin import Plugin
from xixi_core.platform.errors import PlatformError


class Assistant:
    def __init__(self, now):
        self.state = {"state": "running", "last_owner_message_at": now,
                      "last_owner_origin": {"channel": "onebot:22", "peer": "11"}}
        self.events = {}

    def activity_snapshot(self):
        return dict(self.state)

    def enqueue_event(self, event):
        if event["id"] in self.events:
            return {"duplicate": True, "eventTime": self.events[event["id"]]["time"]}
        if event.get("expired"):
            return {"expired": True}
        if event["kind"] == "idle_tick" and (self.state.get("think_running") or self.state.get("think_queue_depth")):
            return {"deferred": True}
        self.events[event["id"]] = event
        return {"accepted": True}


class AutonomyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime.fromisoformat("2026-12-10T08:00:00+08:00").timestamp()
        self.assistant = Assistant(self.now)
        self.context = SimpleNamespace(config={"checkIntervalSeconds": 3600}, data_dir=Path(directory.name),
                                       logger=logging.getLogger(__name__),
                                       services=SimpleNamespace(get=lambda _: self.assistant, provide=lambda *_: None),
                                       http=SimpleNamespace(register=lambda *_: None))
        self.open()

    def open(self):
        self.plugin = Plugin()
        self.plugin._clock = lambda: self.now
        self.plugin.start(self.context)
        self.addCleanup(self.plugin.stop)

    def schedule(self, key, creator="daily", **args):
        return self.plugin.wakeup_schedule({"note": key, **args}, creator=creator, session_id=creator,
                                           origin=self.assistant.state["last_owner_origin"], request_id=key)

    def test_far_dates_share_capacity_and_survive_restart(self):
        absolute = self.schedule("far-date", at="2080-06-12T09:00:00+08:00")
        relative = self.schedule("far-delay", creator="think", delayMinutes=525600)
        self.assertEqual(absolute["dueAt"], "2080-06-12T01:00:00+00:00")
        self.assertEqual(relative["dueAt"], "2027-12-10T00:00:00+00:00")
        for index in range(998):
            if index % 8 == 0:
                self.now += 601
            self.schedule(f"pending-{index}", creator="think" if index % 2 else "daily", delayMinutes=525600)
        self.assertEqual(self.plugin.status()["pendingWakeups"], 1000)
        with self.assertRaisesRegex(PlatformError, "闹钟已满"):
            self.schedule("overflow", delayMinutes=525600)
        self.assertEqual(self.schedule("far-date", at="2080-06-12T09:00:00+08:00"), absolute)
        self.plugin.stop()
        self.open()
        self.assertEqual(self.plugin.status()["pendingWakeups"], 1000)
        page = self.plugin.wakeup_list({"limit": 1})
        self.assertEqual(page["items"], [relative])
        self.assertEqual(page["nextOffset"], 1)
        self.plugin.wakeup_cancel({"wakeupId": relative["wakeupId"]})
        self.schedule("replacement", delayMinutes=525600)
        self.assertEqual(self.plugin.status()["pendingWakeups"], 1000)

    def test_validation_and_session_rate(self):
        for index, args in enumerate([{"at": "2027-02-30T09:00:00+08:00"}, {"at": "2027-01-01T09:00:00"},
                                      {"at": "2026-12-09T09:00:00+08:00"}, {"delayMinutes": 0.5},
                                      {"delayMinutes": 1, "at": "2027-01-01T09:00:00Z"}]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.schedule(f"invalid-{index}", **args)
        for index in range(5):
            self.schedule(f"n-{index}", delayMinutes=60)
        with self.assertRaisesRegex(PlatformError, "短时间"):
            self.schedule("overflow", delayMinutes=60)
        self.schedule("other-session", creator="think", delayMinutes=60)
        self.now += 600
        self.schedule("after-window", delayMinutes=60)

    def test_idle_threshold_cooldown_sleep_and_manual_contact(self):
        self.now += 1799
        self.plugin._tick()
        self.assertFalse(self.assistant.events)
        self.now += 1
        self.assistant.state["think_queue_depth"] = 1
        self.plugin._tick()
        self.assertFalse(self.assistant.events)
        self.assistant.state["think_queue_depth"] = 0
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 1)
        self.now += 1799
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 1)
        self.assistant.state["last_dream_at"] = self.now
        self.now += 86401
        self.plugin._tick()
        self.assertTrue(self.plugin.status()["sleeping"])
        self.assertEqual(len(self.assistant.events), 1)
        self.assistant.state["last_owner_message_at"] = self.now
        self.assertFalse(self.plugin.status()["sleeping"])
        self.assistant.state["last_dream_at"] = self.now + 1
        self.now += 2
        self.assertFalse(self.plugin.mark_contact()["sleeping"])
        self.now += 1800
        self.plugin.pause(True)
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 1)
        self.plugin.pause(False)
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 2)

    def test_two_idle_turns_per_contact_persist_and_new_contact_resets(self):
        self.now += 1800
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 1)
        self.now += 1800
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 2)
        self.plugin.stop()
        self.open()
        self.now += 1800
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 2)
        self.assertIsNone(self.plugin.status()["nextIdleAt"])

        self.assistant.state["last_owner_message_at"] = self.now
        self.now += 1800
        self.plugin._tick()
        self.assertEqual(len(self.assistant.events), 3)

    def test_idle_does_not_make_up_missed_turn_after_two_hours(self):
        self.assistant.state["think_running"] = True
        self.now += 1800
        self.plugin._tick()
        self.assistant.state["think_running"] = False
        self.now += 5400
        self.plugin._tick()
        self.assertFalse(self.assistant.events)

    def test_due_wakeups_ignore_sleep_and_respect_downtime(self):
        due = self.schedule("due", delayMinutes=1)
        expired = self.schedule("expired", delayMinutes=1)
        self.assistant.state.update(state="not_started", last_dream_at=self.now + 1)
        self.now += 180
        self.plugin._tick()
        self.assertEqual(self.plugin.status()["pendingWakeups"], 2)
        self.assistant.state.update(state="running", last_outage={"stopped_at": self.now - 180, "started_at": self.now})
        self.plugin._deliver_wakeup(self.assistant, self.plugin._store.pending(due["wakeupId"]), self.now,
                                    self.assistant.state["last_outage"])
        self.assertIn("因停机延迟了约 2 分钟", self.assistant.events[due["wakeupId"]]["event"]["delayNote"])
        self.now += 21601
        self.plugin._tick()
        self.assertTrue(self.plugin.status()["sleeping"])
        self.assertEqual(set(self.assistant.events), {due["wakeupId"]})
        states = {row["wakeupId"]: row["status"] for row in self.plugin.wakeup_list({"status": "all"})["items"]}
        self.assertEqual(states, {expired["wakeupId"]: "expired", due["wakeupId"]: "fired"})
