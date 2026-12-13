"""Socket-activated file worker running with the original file administrator's UID."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

from werkzeug.serving import make_server, WSGIRequestHandler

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
    server = make_server("unix:///run/xixi-core-files.sock", 0,
                         create_app(settings, FileStore(settings.state_dir / "admin.sqlite3")),
                         threaded=True, fd=3, request_handler=QuietHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
