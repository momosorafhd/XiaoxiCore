"""Socket-activated file worker running with the original file administrator's UID."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import time
from types import SimpleNamespace

from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

from .routes import create_app
from .security import no_links


class FileStore:
    def __init__(self, database):
        self.database = database

    @contextmanager
    def db(self, write=False):
        no_links(self.database)
        for suffix in ("-wal", "-shm"):
            no_links(Path(str(self.database) + suffix), must_exist=False)
        connection = sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def audit(connection, action, target=""):
        connection.execute("INSERT INTO audit(at,action,outcome,target) VALUES(?,?,?,?)",
                           (time.time(), action, "ok", target))


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args):
        pass  # Filenames and query strings are private.


SOCKET_PATH = "/run/xixi-core-files.sock"


def core_identity(cfg):
    import pwd

    accounts = []
    for key in ("core_user", "dsh_user"):
        name = cfg.get(key)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Missing file service setting: {key}")
        accounts.append(pwd.getpwnam(name))
    core, dsh = accounts
    identities = {core.pw_uid, dsh.pw_uid, os.geteuid()}
    if 0 in identities or len(identities) != 3:
        raise ValueError("Core, DSH and file worker need distinct non-root accounts")
    return core.pw_uid, core.pw_gid


def check_socket(path, identity):
    info = os.lstat(path)
    if (not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or (info.st_uid, info.st_gid) != identity):
        raise PermissionError("Expected a 0600 Unix socket owned by Core and its primary group")


def check_listener(fd, path, identity):
    if not hasattr(socket, "SO_PEERCRED"):
        raise RuntimeError("Linux SO_PEERCRED required")
    with socket.socket(fileno=os.dup(fd)) as listener:
        if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                or listener.getsockname() != path):
            raise PermissionError("Unexpected systemd listener")
    check_socket(path, identity)


class FileServer(ThreadedWSGIServer):
    """Authenticate before starting a request thread or parsing HTTP."""

    def __init__(self, path, app, fd, identity):
        check_listener(fd, path, identity)
        self.path = path
        self.identity = identity
        super().__init__("unix://" + path, 0, app, handler=QuietHandler, fd=fd)

    def verify_request(self, request, client_address):
        try:
            check_socket(self.path, self.identity)
            credentials = struct.Struct("iII")
            raw = request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
            pid, uid, gid = credentials.unpack(raw)
            return pid > 0 and (uid, gid) == self.identity
        except (OSError, struct.error):
            return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings", required=True, type=Path)
    args = parser.parse_args()
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        parser.error("Requires the private Unix socket supplied by systemd")
    cfg = json.loads(args.settings.read_text(encoding="utf-8-sig"))
    settings = SimpleNamespace(state_dir=Path(cfg["state_dir"]), files_dir=Path(cfg["files_dir"]),
                               file_roots=cfg["file_roots"], server_files_socket=cfg.get("server_files_socket"),
                               default_file_root=cfg["default_file_root"], max_upload_bytes=cfg["max_upload_bytes"])
    app = create_app(settings, FileStore(settings.state_dir / "admin.sqlite3"))
    with FileServer(SOCKET_PATH, app, 3, core_identity(cfg)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
