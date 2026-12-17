from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from plugins.assistant.forwards import prepare


class ForwardTests(TestCase):
    def run_card(self, parts):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bridge = Mock()
        bridge.forward_nodes.return_value = [{"message": x} for x in parts]
        row = dict(channel="qq", peer="owner", id="a", time=1, text="附言",
                   attachments=[dict(type="forward", data={"id": "test"})])
        out = prepare(row, bridge, Path(tmp.name), None)
        self.assertEqual(out["attachments"], [])
        self.assertEqual(row["text"], "附言")
        files = list(Path(tmp.name).glob("*.txt"))
        self.assertEqual("ask_think" in out["text"], bool(files))
        self.assertNotIn("已交思考层", out["text"])
        if files:
            self.assertIn(str(files[0]), out["text"])
            self.assertEqual(out["text"].splitlines()[-2], "【系统提示】以上仅为转发消息预览。可以通过 `ask_think` 将全文路径交给思考会话，由思考会话派 `work` 阅读完整内容。")
        return out["text"], files

    def test_limit(self):
        for n in (299, 300, 301):
            text, files = self.run_card(["字"*n])
            self.assertEqual(len(files), int(n >= 300))
            self.assertEqual("已按300字截断" in text, n > 300)
            self.assertEqual(text.count("字"*min(n, 300)), 1)

    def test_four(self):
        text, files = self.run_card(["甲","乙","丙","丁","戊"*300])
        self.assertNotIn("戊", text)
        self.assertIn("戊"*300, files[0].read_text(encoding="utf8"))
        self.assertNotIn("截断", text)

    def test_image(self):
        text, files = self.run_card([[{"type":"image","data":{"url":"secret"}}]])
        self.assertIn("【图片】", text)
        self.assertNotIn("secret", text)
        self.assertFalse(files)

    def test_empty(self):
        self.assertIn("读取失败", self.run_card([])[0])
