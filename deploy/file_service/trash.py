"""Browse the existing shared recycle batches and purge explicitly selected entries."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import stat

from .filetree import PREVIEW, TRASH_DIRECTORY, entry_revision, tree_filename
from .security import Problem, file_id

DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


@contextmanager
def child_dir(parent, name, *, private=False):
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise Problem("trash_unavailable", 503)
        yield fd
    finally:
        os.close(fd)


class RecycleBin:
    def __init__(self, tree):
        self.tree = tree

    @contextmanager
    def area(self):
        root = self.tree._root("shared")
        with self.tree._dir(root, []) as (parent, _):
            with child_dir(parent, TRASH_DIRECTORY, private=True) as fd:
                yield root, fd

    def origin(self, fd):
        index = os.open(".origin.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(index, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32768:
                raise Problem("trash_metadata_invalid", 409)
            try:
                parent = self.tree._parts(json.loads(stream.read(32769))["parent"])
            except (ValueError, KeyError, TypeError) as exc:
                raise Problem("trash_metadata_invalid", 409) from exc
        return parent, info.st_mtime

    def contents(self, root, fd, batch, origin, deleted_at, parts):
        entries = []
        for name in os.listdir(fd):
            try:
                tree_filename(name)
                self.tree._require_write(root, origin + parts + [name])
                info = self.tree._stat(fd, None, name)
            except (Problem, OSError):
                continue
            entries.append({"batch": batch, "name": name, "path": "/".join([*parts, name]),
                            "original": "/".join([*origin, *parts, name]), "deleted_at": deleted_at,
                            "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                            "size": info.st_size, "revision": entry_revision(info)})
        return entries

    @contextmanager
    def _item(self, root, fd, batch, parts):
        with ExitStack() as stack:
            opened = stack.enter_context(child_dir(fd, file_id(batch), private=True))
            origin, deleted = self.origin(opened)
            if parts:
                self.tree._require_write(root, origin + [parts[0]])
            for part in parts:
                opened = stack.enter_context(child_dir(opened, part))
            yield opened, origin, deleted

    def list(self, batch, path):
        parts = self.tree._parts(path)
        if parts and not batch:
            raise Problem("invalid_selection")
        try:
            with self.area() as (root, fd):
                if batch:
                    with self._item(root, fd, batch, parts) as (opened, origin, deleted):
                        items = self.contents(root, opened, batch, origin, deleted, parts)
                    return {"items": sorted(items, key=lambda x: (x["type"] != "directory", x["name"].casefold()))}
                items = []
                skipped = 0
                for identity in os.listdir(fd):
                    if not re.fullmatch("[a-f0-9]{32}", identity):
                        continue
                    try:
                        with self._item(root, fd, identity, []) as (opened, origin, deleted):
                            items.extend(self.contents(root, opened, identity, origin, deleted, []))
                    except (Problem, OSError):
                        skipped += 1
                        continue
                return {"items": sorted(items, key=lambda x: (-x["deleted_at"], x["original"])), "unavailable": skipped}
        except FileNotFoundError:
            if not batch:
                return {"items": []}
            raise Problem("entry_unavailable", 404) from None
        except OSError:
            raise Problem("trash_unavailable", 409) from None

    def open_file(self, batch, path):
        parts = self.tree._parts(path, False)
        try:
            with self.area() as (root, fd):
                with self._item(root, fd, batch, parts[:-1]) as (opened, origin, _):
                    self.tree._require_write(root, origin + parts)
                    before = self.tree._stat(opened, None, parts[-1])
                    if not stat.S_ISREG(before.st_mode):
                        raise Problem("not_file")
                    stream = os.fdopen(self.tree._open(opened, None, parts[-1], os.O_RDONLY | os.O_NONBLOCK), "rb")
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(before, info):
                        stream.close()
                        raise Problem("file_changed", 409)
                    return parts[-1], stream
        except OSError:
            raise Problem("entry_unavailable", 404) from None

    def preview(self, batch, path):
        _, stream = self.open_file(batch, path)
        with stream:
            data = stream.read(PREVIEW + 1)
        if len(data) > PREVIEW:
            raise Problem("file_too_large", 413)
        try:
            return {"text": data.decode("utf-8")}
        except UnicodeError:
            raise Problem("not_utf8") from None

    @staticmethod
    def mount_id(fd):
        for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
            if line.startswith("mnt_id:"):
                return line.split()[1]
        raise Problem("trash_unavailable", 503)

    def remove(self, parent, name, mount):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            with child_dir(parent, name) as folder:
                if self.mount_id(folder) != mount or not os.path.samestat(info, os.fstat(folder)):
                    raise Problem("trash_mount_changed", 409)
                for child in os.listdir(folder):
                    self.remove(folder, child, mount)
            os.rmdir(name, dir_fd=parent)
        else:
            os.unlink(name, dir_fd=parent)

    def purge(self, entries):
        if not isinstance(entries, list) or not 1 <= len(entries) <= 200:
            raise Problem("invalid_selection")
        selected = []
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"batch","name","revision"}:
                raise Problem("invalid_selection")
            revision = item["revision"]
            if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision):
                raise Problem("invalid_selection")
            selected.append((file_id(item["batch"]), tree_filename(item["name"]), revision))
        done, failed = [], []
        try:
            with self.tree.upload_start_lock, self.area() as (root, fd):
                for batch, name, revision in selected:
                    target = {"batch": batch, "name": name}
                    try:
                        with child_dir(fd, batch, private=True) as folder:
                            origin, _ = self.origin(folder)
                            self.tree._require_write(root, origin + [name])
                            if entry_revision(self.tree._stat(folder, None, name)) != revision:
                                raise Problem("file_changed", 409)
                            self.remove(folder, name, self.mount_id(folder))
                            if os.listdir(folder) == [".origin.json"]:
                                os.unlink(".origin.json", dir_fd=folder)
                                os.rmdir(batch, dir_fd=fd)
                        done.append(target)
                    except Problem as exc:
                        failed.append({**target, "error": exc.code})
                    except OSError:
                        failed.append({**target, "error": "entry_unavailable"})
        except FileNotFoundError:
            raise Problem("entry_unavailable", 404) from None
        return {"deleted": done, "failed": failed}
