import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
from file_service.worker import FileServer, check_listener, core_identity


@unittest.skipUnless(sys.platform == "linux", "Linux peer credentials")
class FileGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/guard.sock"
        self.identity = os.geteuid(), os.getegid()
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.path)
        os.chmod(self.path, 0o600)
        self.listener.listen()

    def test_accounts(self):
        with self.assertRaises(ValueError):
            core_identity({})
        users = {"core": SimpleNamespace(pw_uid=101, pw_gid=200),
                 "model": SimpleNamespace(pw_uid=102, pw_gid=201)}
        with patch("pwd.getpwnam", side_effect=users.__getitem__), patch("os.geteuid", return_value=103):
            self.assertEqual(core_identity(dict(core_user="core", dsh_user="model")), (101, 200))
            with self.assertRaises(ValueError):
                core_identity(dict(core_user="core", dsh_user="core"))

    def test_listener(self):
        fd = self.listener.fileno()
        check_listener(fd, self.path, self.identity)
        for path, identity in [(self.path + ".other", self.identity), (self.path, (999999, 999999))]:
            with self.assertRaises(PermissionError):
                check_listener(fd, path, identity)
        os.chmod(self.path, 0o660)
        with self.assertRaises(PermissionError):
            check_listener(fd, self.path, self.identity)

    def test_peer_and_permission_drift(self):
        with FileServer(self.path, lambda *_: (), self.listener.fileno(), self.identity) as server:
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(self.path)
                peer, address = server.get_request()
                with peer:
                    self.assertTrue(server.verify_request(peer, address))
                    with patch("file_service.worker.check_socket"):
                        with patch.object(server, "identity", (self.identity[0] + 1, self.identity[1])):
                            self.assertFalse(server.verify_request(peer, address))
                        with patch.object(server, "identity", (self.identity[0], self.identity[1] + 1)):
                            self.assertFalse(server.verify_request(peer, address))
                    os.chmod(self.path, 0o666)
                    self.assertFalse(server.verify_request(peer, address))
