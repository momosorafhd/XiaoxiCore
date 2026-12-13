import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/xixi-core"))
from xixi_core.modules.persona import PersonaStore


class UpgradeTest(unittest.TestCase):
    def test_old_factory_and_custom(self):
        for old in ("{sender}，{sentAt}：\n{text}",
                    "发件人：{sender}\n时间：{sentAt}\n【提醒：回复主人必须调用 send_message 工具发送，直接输出文本主人看不到；无需打扰时可静默。】\n{text}"):
            with self.subTest(old=old), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "persona.sqlite3"
                p = PersonaStore(path)
                try:
                    p.store.execute("UPDATE injection_templates SET body=? WHERE id='message.owner'", (old,))
                    p.store.execute("UPDATE injection_templates SET enabled=1 WHERE id='message.provenance'")
                    p.injections.set(dict(id="daily.role", body="Custom role"))
                    p.injections.set(dict(id="initial.intro", body="Custom intro"))
                finally:
                    p.close()
                for _ in range(2):
                    p = PersonaStore(path)
                    try:
                        self.assertEqual(p.injections.get("message.owner")["version"], 2)
                        self.assertEqual(p.injections.get("daily.role")["body"], "Custom role")
                        self.assertEqual(p.injections.get("initial.intro")["body"], "Custom intro")
                        text = p.run_text("daily", [dict(id="1", time=1795000000, channel="local", text="hello")])
                        self.assertIn("send_message", text)
                        self.assertIn("要简短", text)
                        self.assertNotIn("接收时间", text)
                        self.assertEqual(text.count("hello"), 1)
                    finally:
                        p.close()

    def test_custom_body_and_explicit_enable_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "persona.sqlite3"
            p = PersonaStore(path)
            try:
                p.store.execute("UPDATE injection_templates SET body=? WHERE id='message.owner'", ("custom {text}",))
                p.injections.set(dict(id="message.provenance", enabled=True))
            finally:
                p.close()
            p = PersonaStore(path)
            try:
                self.assertEqual(p.injections.get("message.owner")["body"], "custom {text}")
                self.assertTrue(p.injections.get("message.provenance")["enabled"])
            finally:
                p.close()
