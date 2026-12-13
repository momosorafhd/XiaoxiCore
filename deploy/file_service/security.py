"""Filename, descriptor and input validation shared by the file routes."""
import os
import re
import stat
from pathlib import Path


class Problem(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code, self.status = code, status
        super().__init__(code)


def exact(value, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        raise Problem("invalid_schema")
    return value


def file_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise Problem("invalid_file_id")
    return value


def no_links(path: Path, *, must_exist=True):
    """Reject symlinks and Windows reparse points at every existing component."""
    if not path.is_absolute() or ".." in path.parts:
        raise Problem("unsafe_path")
    for item in [*reversed(path.parents), path]:
        try:
            info = item.lstat()
        except FileNotFoundError:
            if must_exist and item == path:
                raise Problem("missing_path") from None
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise Problem("links_forbidden")
    return path


def open_regular(path: Path):
    no_links(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise Problem("unsafe_file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    stream = os.fdopen(fd, "rb")
    actual = os.fstat(stream.fileno())
    if (before.st_dev, before.st_ino) != (actual.st_dev, actual.st_ino) or actual.st_nlink != 1:
        stream.close()
        raise Problem("file_changed", 409)
    return stream


def ordinary_filename(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 160 or "\x00" in value:
        raise Problem("invalid_text")
    if value in {".", ".."} or value.startswith(".") or value.rstrip(". ") != value:
        raise Problem("unsafe_filename")
    if any(c in value for c in '/\\:<>"|?*') or any(ord(c) < 32 for c in value):
        raise Problem("unsafe_filename")
    stem = value.split(".")[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise Problem("unsafe_filename")
    lower = value.lower()
    if lower.endswith((".key", ".pem", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3")) or any(
        term in lower for term in ("credential", "password", "secret", "id_rsa", "id_ed25519", "auth.json", "master.key", "persona", "角色卡", "密码", "密钥", "凭据")
    ):
        raise Problem("use_secret_or_persona_form")
    return value
