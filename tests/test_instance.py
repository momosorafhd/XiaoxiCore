import json
from pathlib import Path
import secrets
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.init_instance import initialize
from xixi_core.platform.app import CoreApp
from xixi_core.platform.auth import AuthStore
from xixi_core.platform.http import create_app
from xixi_core.modules.persona import PersonaStore


class InstanceTest(unittest.TestCase):
    def test_fresh_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            profile = folder / "user.json"
            profile.write_text(json.dumps(dict(username="River", qq="11", bot_qq="22")))
            (folder / "role.md").write_text("Role {literal}")
            initialize(folder)
            with self.assertRaises(FileExistsError):
                initialize(folder)
            data = folder / "data"
            persona = PersonaStore(data / "modules/persona/persona.sqlite3")
            try:
                for kind in ("daily", "think", "work"):
                    parts = {s["id"]: s["text"] for s in persona.session_sections(kind)}
                    if kind == "work":
                        self.assertNotIn("daily.role", parts)
                    else:
                        self.assertIn("River", parts["daily.role"])
                        self.assertIn("Role {literal}", parts["daily.role"])
            finally:
                persona.close()
            config = folder / "platform.json"
            bridge = json.loads(config.read_text(encoding="utf8"))["modules"]["message_bridge"]["config"]
            self.assertEqual((bridge["mode"], bridge["ownerId"], bridge["botId"]), ("offline", "11", "22"))
            password = secrets.token_urlsafe(24)
            AuthStore.initialize(data / "owner.auth.json", password=password)
            core = CoreApp(config, data)
            try:
                self.assertEqual(core.start()["modules"]["error"], 0)
                client = create_app(core).test_client()
                origin = "http://127.0.0.1:18910"
                self.assertEqual(client.get("/health", base_url=origin).status_code, 200)
                token = client.get("/api/auth/session", base_url=origin).json["csrf"]
                login = client.post("/api/auth/login", base_url=origin, json={"password": password},
                                    headers={"Origin": origin, "X-CSRF-Token": token})
                self.assertEqual(login.status_code, 200)
                self.assertEqual(client.get("/persona", base_url=origin).status_code, 200)
            finally:
                core.close()
