from unittest import TestCase
from unittest.mock import Mock
from plugins.assistant.plugin import Plugin
from plugins.assistant.state import Store, message_record
from plugins.message_bridge.plugin import Plugin as Bridge


class QuoteTests(TestCase):
    def setUp(self):
        self.bot = Plugin()
        self.bot._store = Store(":memory:")
        self.addCleanup(self.bot._store.close)
        bridge = Bridge()
        bridge.config = {"botId": "1"}
        bridge.owner_ids = ["2", "3"]
        bridge.transport = Mock()
        self.call = bridge.transport.call
        self.bot._service = Mock(return_value=bridge)
        self.row = message_record(dict(id="8", channel="onebot:1", peer="2", time=10, text="↑",
            attachments=[{"type": "reply", "data": {"id": "7"}}, {"type": "image", "data": {}}]))
        self.raw = dict(message_type="private", message_id=7, sender=dict(user_id=2, nickname="桃子"),
                        message=[dict(type="text", data={"text": "第一行\n第二行"})])
        self.call.return_value = self.raw

    def show(self):
        return self.bot._present_private(self.row, None)

    def test_original(self):
        shown = self.show()
        self.assertEqual(shown["text"], "【引用消息】\n【发件人】桃子\n【引用正文】第一行\n第二行\n【本轮正文】↑")
        self.assertEqual(shown["attachments"], self.row["attachments"][1:])
        self.assertNotIn("replyTo", shown)
        self.assertEqual(self.row["text"], "↑")
        self.assertEqual(self.row["replyTo"]["messageId"], "7")

    def test_bot(self):
        self.raw.update(sender=dict(user_id=1, nickname="助手"), target_id=2)
        self.assertIn("【发件人】助手", self.show()["text"])

    def test_other_chat(self):
        for changes in [dict(message_type="group"), dict(sender=dict(user_id=3)),
                        dict(sender=dict(user_id=1), target_id=3), dict(message_id=9)]:
            self.call.return_value = dict(self.raw, **changes)
            self.assertIn("未取得原文", self.show()["text"])

    def test_local(self):
        self.call.side_effect = TimeoutError()
        self.bot._store.enqueue(dict(self.row, id="7", text="本地原文"), hold=False)
        self.assertIn("【引用正文】本地原文", self.show()["text"])
