"""Encrypted named credential vault (stdlib HMAC-SHA256 + SHA256-CTR). Never returns plaintext via HTTP."""
from contextlib import closing
import hashlib
import hmac
import os
import secrets
import sqlite3
import struct
import time
import uuid
from pathlib import Path

from ...platform.errors import PlatformError


def _xor_stream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    enc_key = hashlib.sha256(b"xixi-vault-enc:" + key).digest()
    pos = 0
    counter = 0
    while pos < len(data):
        block = hashlib.sha256(enc_key + nonce + struct.pack(">I", counter)).digest()
        chunk = data[pos:pos + 32]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ block[i]
        pos += len(chunk)
        counter += 1
    return bytes(out)


def encrypt_value(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    ct = _xor_stream(key, nonce, plaintext)
    mac_key = hashlib.sha256(b"xixi-vault-mac:" + key).digest()
    tag = hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()
    return ct + tag


def decrypt_value(key: bytes, nonce: bytes, blob: bytes, aad: bytes) -> bytes:
    if len(blob) < 32:
        raise ValueError("ciphertext corrupted")
    ct, tag = blob[:-32], blob[-32:]
    mac_key = hashlib.sha256(b"xixi-vault-mac:" + key).digest()
    expected = hmac.new(mac_key, aad + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("authentication tag mismatch")
    return _xor_stream(key, nonce, ct)


class CredentialVault:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.key_path = self.dir / "vault.key"
        self.db_path = self.dir / "vault.sqlite3"
        self._key = self._load_or_create_key()
        self._init_db()

    def _load_or_create_key(self) -> bytes:
        if self.key_path.exists():
            raw = self.key_path.read_bytes()
            if len(raw) == 32:
                return raw
            raise RuntimeError("vault.key length invalid")
        if self.db_path.exists():
            raise RuntimeError("凭据库已存在但密钥缺失，请恢复原密钥")
        key = secrets.token_bytes(32)
        fd = os.open(str(self.key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            if os.write(fd, key) != len(key):
                raise OSError("凭据密钥写入不完整")
            os.fsync(fd)
        finally:
            os.close(fd)
        return key

    def _conn(self):
        con = sqlite3.connect(str(self.db_path), timeout=5)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self):
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS credentials("
                "id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, notes TEXT NOT NULL, "
                "revision INTEGER NOT NULL, nonce BLOB NOT NULL UNIQUE, ciphertext BLOB NOT NULL, updated REAL NOT NULL)"
            )
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def list_metadata(self):
        with closing(self._conn()) as con, con:
            rows = con.execute("SELECT id, name, notes, revision, updated FROM credentials ORDER BY name").fetchall()
        return [{**dict(r), "present": True} for r in rows]

    def read(self, name):
        """Resolve a credential inside the Core process."""
        with closing(self._conn()) as con:
            row = con.execute("SELECT id, nonce, ciphertext FROM credentials WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        return decrypt_value(self._key, row["nonce"], row["ciphertext"], row["id"].encode("ascii")).decode("utf-8")

    def put(self, data: dict):
        if not isinstance(data, dict):
            raise PlatformError("invalid_credential", "请求格式无效")
        name = str(data.get("name", "")).strip()
        notes = str(data.get("notes", "")).strip()
        value = data.get("value")
        if not name or len(name) > 120:
            raise PlatformError("invalid_credential", "凭据名称需为 1～120 个字符")
        if len(notes) > 2000:
            raise PlatformError("invalid_credential", "备注最多 2000 个字符")
        now = time.time()
        with closing(self._conn()) as con, con:
            existing = con.execute("SELECT * FROM credentials WHERE name=?", (name,)).fetchone()
            if existing is None:
                if not isinstance(value, str) or not value:
                    raise PlatformError("invalid_credential", "新建凭据必须提供值")
                if len(value.encode("utf-8")) > 65536:
                    raise PlatformError("invalid_credential", "凭据值过大", 413)
                cid = uuid.uuid4().hex
                nonce = secrets.token_bytes(16)
                ct = encrypt_value(self._key, nonce, value.encode("utf-8"), cid.encode("ascii"))
                con.execute(
                    "INSERT INTO credentials VALUES(?,?,?,?,?,?,?)",
                    (cid, name, notes, 1, nonce, ct, now),
                )
                return {"id": cid, "name": name, "notes": notes, "revision": 1, "updated": now, "present": True}
            cid = existing["id"]
            rev = existing["revision"] + 1
            if isinstance(value, str) and value:
                if len(value.encode("utf-8")) > 65536:
                    raise PlatformError("invalid_credential", "凭据值过大", 413)
                nonce = secrets.token_bytes(16)
                ct = encrypt_value(self._key, nonce, value.encode("utf-8"), cid.encode("ascii"))
            else:
                nonce, ct = existing["nonce"], existing["ciphertext"]
            con.execute(
                "UPDATE credentials SET notes=?, revision=?, nonce=?, ciphertext=?, updated=? WHERE id=?",
                (notes, rev, nonce, ct, now, cid),
            )
            return {"id": cid, "name": name, "notes": notes, "revision": rev, "updated": now, "present": True}

    def delete(self, name: str):
        with closing(self._conn()) as con, con:
            cur = con.execute("DELETE FROM credentials WHERE name=?", (name,))
            if cur.rowcount == 0:
                raise PlatformError("credential_not_found", "凭据不存在", 404)
        return {"deleted": name}
