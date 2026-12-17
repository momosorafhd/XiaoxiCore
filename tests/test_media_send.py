"""Unit tests for safe media/file validation, zip bundling, and Core send_image/send_file tools."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PKG = ROOT / "packages" / "xixi-core"
if str(PKG) not in sys.path:
    sys.path.insert(0, str(PKG))

from plugins.message_bridge import media as bridge_media
from plugins.message_bridge.plugin import Plugin as MessageBridgePlugin
from plugins.dsh_bridge.plugin import (
    DshService,
    MEDIA_TOOLS,
    TASK_DAILY_TOOLS,
    TASK_THINK_TOOLS,
    TASK_WORK_TOOLS,
)

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class MediaValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.base = self.root / "dsh-clean"
        self.scratch = self.base / "scratch"
        self.projects = self.base / "projects"
        self.shared = self.root / "shared"
        self.outside = self.root / "outside"
        self.share_host = self.root / "qq-share"
        for d in (self.scratch, self.projects, self.shared, self.outside, self.share_host):
            d.mkdir(parents=True, exist_ok=True)
        self.allowed = (str(self.scratch), str(self.projects), str(self.shared))

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_image_relative_and_stage(self):
        img = self.scratch / "shot.png"
        img.write_bytes(TINY_PNG)
        old = self.share_host / "stale.png"
        old.write_bytes(b"old")
        ancient = time.time() - 5 * 86400
        os.utime(old, (ancient, ancient))

        validated = bridge_media.validate_image_path(
            "scratch/shot.png", base_dir=str(self.base), allowed_roots=self.allowed,
        )
        self.assertEqual(validated["displayName"], "shot.png")
        self.assertEqual(validated["format"], "png")
        staged = bridge_media.stage_image(
            validated, share_host=str(self.share_host), share_container="/app/.local/share",
        )
        self.assertTrue(staged["containerFile"].startswith("file:///app/.local/share/"))
        self.assertTrue((self.share_host / staged["stagedName"]).is_file())
        self.assertTrue(old.exists())
        copy = self.share_host / staged["stagedName"]
        self.assertEqual(staged["containerFile"], "file:///app/.local/share/" + staged["stagedName"])
        for name in ("ordinary.txt", ".tmp-abcd"):
            other = copy.parent / name
            other.write_bytes(b"keep")
            os.utime(other, (ancient, ancient))
        os.utime(copy, (ancient, ancient))
        fresh = bridge_media.stage_files(bridge_media.validate_file_paths([str(img)], allowed_roots=self.allowed),
                                         share_host=self.share_host)
        self.assertEqual(fresh["containerPath"], "/app/.local/share/" + fresh["stagedName"])
        self.assertTrue((self.share_host / fresh["stagedName"]).exists())
        self.assertFalse(copy.exists())
        self.assertTrue(all((copy.parent / n).exists() for n in ("ordinary.txt", ".tmp-abcd")))

    def test_rejects_fake_image_and_non_image_suffix(self):
        fake = self.scratch / "fake.png"
        fake.write_text("not a png", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "不是有效的图片"):
            bridge_media.validate_image_path(str(fake), base_dir=str(self.base), allowed_roots=self.allowed)

        doc = self.scratch / "note.md"
        doc.write_text("hello", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "仅支持"):
            bridge_media.validate_image_path(str(doc), base_dir=str(self.base), allowed_roots=self.allowed)

    def test_rejects_outside_sensitive_and_empty_files(self):
        secret = self.outside / "secret.txt"
        secret.write_text("nope", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "白名单"):
            bridge_media.resolve_allowed_file(str(secret), base_dir=str(self.base), allowed_roots=self.allowed)
        with self.assertRaisesRegex(ValueError, "白名单"):
            bridge_media.resolve_allowed_file("../outside/secret.txt", base_dir=str(self.base), allowed_roots=self.allowed)

        for bad_name in (".env", ".env.prod", "id.pem", "data.sqlite3", "backup.age"):
            p = self.scratch / bad_name
            p.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "凭据或数据库"):
                bridge_media.resolve_allowed_file(str(p), base_dir=str(self.base), allowed_roots=self.allowed)

        vault_dir = self.scratch / "vault"
        vault_dir.mkdir()
        vp = vault_dir / "note.txt"
        vp.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "敏感目录"):
            bridge_media.resolve_allowed_file(str(vp), base_dir=str(self.base), allowed_roots=self.allowed)

        empty = self.scratch / "empty.txt"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "空文件"):
            bridge_media.resolve_allowed_file(str(empty), base_dir=str(self.base), allowed_roots=self.allowed)

    def test_rejects_symlink_even_pointing_inside_whitelist(self):
        real = self.scratch / "real.txt"
        real.write_text("ok", encoding="utf-8")
        link = self.scratch / "link.txt"
        try:
            os.symlink(real, link)
        except OSError:
            self.skipTest("Symlink creation requires privileges on this Windows host")
        with self.assertRaisesRegex(ValueError, "符号链接"):
            bridge_media.resolve_allowed_file(str(link), base_dir=str(self.base), allowed_roots=self.allowed)

    def test_bundle_multiple_files_dedupes_names(self):
        d1 = self.scratch / "a"
        d2 = self.scratch / "b"
        d1.mkdir()
        d2.mkdir()
        f1 = d1 / "draft.md"
        f2 = d2 / "draft.md"
        f1.write_text("one", encoding="utf-8")
        f2.write_text("two", encoding="utf-8")

        validated = bridge_media.validate_file_paths(
            ["scratch/a/draft.md", "scratch/b/draft.md"],
            bundle_name="测试包",
            base_dir=str(self.base),
            allowed_roots=self.allowed,
        )
        self.assertTrue(validated["bundled"])
        self.assertEqual(validated["displayName"], "测试包.zip")
        staged = bridge_media.stage_files(
            validated, share_host=str(self.share_host), share_container="/app/.local/share",
        )
        self.assertEqual(staged["containerPath"], "/app/.local/share/" + staged["stagedName"])
        zip_path = self.share_host / staged["stagedName"]
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as zf:
            self.assertEqual(sorted(zf.namelist()), ["draft-2.md", "draft.md"])


class CoreToolScopeTests(unittest.TestCase):
    def test_media_tools_in_all_three_layers(self):
        for tool in MEDIA_TOOLS:
            self.assertIn(tool, TASK_DAILY_TOOLS)
            self.assertIn(tool, TASK_THINK_TOOLS)
            self.assertIn(tool, TASK_WORK_TOOLS)

    def test_validate_config_accepts_media_options(self):
        MessageBridgePlugin.validate_config({
            "mode": "offline",
            "mediaBaseDir": str(Path(tempfile.gettempdir()).resolve()),
            "mediaAllowedRoots": [str(Path(tempfile.gettempdir()).resolve())],
            "mediaShareHostDir": str(Path(tempfile.gettempdir()).resolve()),
            "mediaShareContainerDir": "/app/.local/share",
        })

    def test_send_file_accepts_uuid_file_id_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / "scratch"
            share = root / "qq-share"
            scratch.mkdir()
            share.mkdir()
            doc = scratch / "note.md"
            doc.write_text("hello", encoding="utf-8")

            calls = []

            class FakeTransport:
                def call(self, action, params, *, cancel_event=None, timeout=10):
                    calls.append((action, params, timeout))
                    return {"file_id": "00000000000000000000000000000000_00000000-0000-4000-8000-000000000001"}

            plugin = MessageBridgePlugin()
            plugin.config = {
                "botId": "10005",
                "ownerId": "10002",
                "mediaBaseDir": str(root),
                "mediaAllowedRoots": [str(scratch)],
                "mediaShareHostDir": str(share),
                "mediaShareContainerDir": "/app/.local/share",
            }
            plugin.owner_ids = ["10002"]
            plugin.last_owner_id = "10002"
            plugin.transport = FakeTransport()
            plugin.sent = 0

            res = plugin.send_file({"channel": "onebot:10005", "peer": "10002"}, ["scratch/note.md"])
            self.assertEqual(res["id"], "00000000000000000000000000000000_00000000-0000-4000-8000-000000000001")
            self.assertEqual(res["fileId"], res["id"])
            self.assertEqual(calls[0][0], "upload_private_file")
            self.assertEqual(calls[0][2], 90)

    def test_dsh_bridge_dispatches_send_image_and_file(self):
        calls = []

        class FakeAssistant:
            def send_outbound_media(self, session, turn, request_id, origin, media_kind, **kw):
                calls.append((session, turn, request_id, origin, media_kind, kw))
                return {"status": "sent", "receipt": {"id": "msg-1"}}

        class FakeServices:
            def get(self, name):
                if name == "assistant":
                    return FakeAssistant()
                raise KeyError(name)

        class FakeCtx:
            services = FakeServices()
            data_dir = Path(tempfile.gettempdir())

        svc = DshService(None, "mock", "tok", FakeCtx(), 30)
        res_img = svc.handle_tool({
            "sessionKind": "work",
            "sessionId": "s1",
            "inputId": "in1",
            "tool": "send_image",
            "args": {"path": "scratch/a.png"},
            "requestId": "req-1",
        })
        self.assertTrue(res_img["ok"])
        res_file = svc.handle_tool({
            "sessionKind": "daily",
            "sessionId": "s2",
            "inputId": "in2",
            "tool": "send_file",
            "args": {"paths": ["scratch/a.md", "scratch/b.md"], "bundleName": "pack.zip"},
            "requestId": "req-2",
            "origin": {"channel": "onebot:10005", "peer": "10000"},
        })
        self.assertTrue(res_file["ok"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][4], "image")
        self.assertEqual(calls[0][5]["kind"], "work")
        self.assertEqual(calls[1][4], "file")
        self.assertEqual(calls[1][5]["bundle_name"], "pack.zip")

        bad = svc.handle_tool({
            "sessionKind": "daily",
            "sessionId": "s2",
            "inputId": "in2",
            "tool": "send_image",
            "args": {"path": "scratch/a.png", "extra": 1},
            "requestId": "req-3",
        })
        self.assertFalse(bad["ok"])


if __name__ == "__main__":
    unittest.main()
