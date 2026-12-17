"""Safe local media/file validation, zip bundling, and SnowLuma staging."""
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import time
import uuid
import zipfile

DEFAULT_BASE_DIR = str(Path.home() / ".config/xiaoxi-core/private/workspace")
DEFAULT_ALLOWED_ROOTS = tuple(str(Path(DEFAULT_BASE_DIR) / name) for name in ("scratch", "projects"))
DEFAULT_SHARE_HOST = str(Path.home() / ".local/share/xiaoxi-core/qq-share")
DEFAULT_SHARE_CONTAINER = "/app/.local/share"

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_BUNDLE_FILES = 200
PRUNE_AGE_SECONDS = 3 * 86400

DENY_SUFFIXES = frozenset({
    ".env", ".key", ".pem", ".p12", ".pfx", ".sqlite3", ".sqlite", ".db", ".age",
})
DENY_PARTS = frozenset({"vault", "credentials", ".ssh", ".gnupg", ".git"})


def _safe_filename(name, *, max_len=120):
    bad = '/\\:*?"<>|\n\r\t\x00'
    cleaned = "".join("_" if ch in bad else ch for ch in str(name).strip())
    cleaned = cleaned.strip(". ")
    if not cleaned:
        cleaned = "file"
    if len(cleaned) > max_len:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 16:
            cleaned = stem[: max_len - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:max_len]
    return cleaned


def _detect_image_format(path):
    with path.open("rb") as fh:
        head = fh.read(16)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _has_symlink_component(candidate, matched_root):
    """Reject symlinks on the target itself or any directory under matched_root."""
    if candidate.is_symlink():
        return True
    try:
        rel = candidate.relative_to(matched_root)
    except ValueError:
        return True
    cur = matched_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _is_denied_name(name):
    low = name.lower()
    if low == ".env" or low.startswith(".env."):
        return True
    for suffix in DENY_SUFFIXES:
        if low.endswith(suffix):
            return True
    return False


def resolve_allowed_file(path_str, *, base_dir=DEFAULT_BASE_DIR, allowed_roots=DEFAULT_ALLOWED_ROOTS,
                         max_bytes=MAX_FILE_BYTES):
    if not isinstance(path_str, str) or not path_str.strip() or "\x00" in path_str:
        raise ValueError("文件路径无效")
    raw = Path(path_str.strip())
    if not raw.is_absolute():
        raw = Path(base_dir) / raw

    # Reject symlinks BEFORE resolving.
    if raw.is_symlink():
        raise ValueError(f"拒绝发送符号链接：{path_str}")

    try:
        resolved = raw.resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f"文件不存在：{path_str}") from None
    except OSError as exc:
        raise ValueError(f"无法访问文件：{path_str}（{type(exc).__name__}）") from None

    if not resolved.is_file():
        raise ValueError(f"不是普通文件：{path_str}")

    resolved_roots = [Path(r).resolve() for r in allowed_roots]
    matched_root = None
    for root in resolved_roots:
        if resolved == root or root in resolved.parents:
            matched_root = root
            break
    if matched_root is None:
        raise ValueError(f"不在允许发送的目录白名单内：{path_str}")

    # Also check raw path components under the matched root if raw wasn't using `..`
    try:
        raw_norm = Path(os.path.normpath(str(raw)))
        if raw_norm == matched_root or matched_root in raw_norm.parents:
            if _has_symlink_component(raw_norm, matched_root):
                raise ValueError(f"路径包含符号链接，拒绝发送：{path_str}")
    except OSError:
        raise ValueError(f"无法核验路径：{path_str}") from None

    if _is_denied_name(resolved.name):
        raise ValueError(f"拒绝发送疑似凭据或数据库文件：{resolved.name}")
    if any(part.lower() in DENY_PARTS for part in resolved.parts):
        raise ValueError(f"拒绝发送敏感目录内的文件：{resolved.name}")

    size = resolved.stat().st_size
    if size <= 0:
        raise ValueError(f"不能发送空文件：{resolved.name}")
    if size > max_bytes:
        limit_mb = max_bytes // (1024 * 1024)
        raise ValueError(f"文件超过上限 {limit_mb}MB：{resolved.name}")
    return resolved, size


STAGING = "xixi-outbound"


def _staging_dir(share_host):
    root = Path(share_host) / STAGING
    if not root.is_absolute() or any(p.is_symlink() or p.is_junction() for p in (root, *root.parents)):
        raise ValueError("发送暂存目录必须是独立的真实目录")
    return root


def prune_staged(share_host, *, max_age_seconds=PRUNE_AGE_SECONDS):
    root = _staging_dir(share_host)
    if not root.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    for entry in root.iterdir():
        try:
            if (re.fullmatch(r"xixi-[0-9a-f]{32}-.+", entry.name)
                    and not entry.is_symlink() and entry.is_file() and entry.stat().st_mtime < cutoff):
                entry.unlink()
        except OSError:
            pass


def _stage_copy(source, display_name, share_host):
    root = _staging_dir(share_host)
    root.mkdir(parents=True, exist_ok=True)
    prune_staged(share_host)
    safe = _safe_filename(display_name)
    staged_name = f"xixi-{uuid.uuid4().hex}-{safe}"
    tmp_path = root / f".tmp-{uuid.uuid4().hex}"
    final_path = root / staged_name
    try:
        with source.open("rb") as src, tmp_path.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, final_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path


def _stage_zip(files, display_name, share_host, *, max_bytes=MAX_FILE_BYTES):
    root = _staging_dir(share_host)
    root.mkdir(parents=True, exist_ok=True)
    prune_staged(share_host)
    safe = _safe_filename(display_name)
    if not safe.lower().endswith(".zip"):
        safe = _safe_filename(safe + ".zip")
    staged_name = f"xixi-{uuid.uuid4().hex}-{safe}"
    tmp_path = root / f".tmp-{uuid.uuid4().hex}.zip"
    final_path = root / staged_name
    used, next_number = set(), {}
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file_path in files:
                arc = file_path.name
                key = arc.casefold()
                number = next_number.get(key, 2)
                while arc.casefold() in used:
                    arc = f"{file_path.stem}-{number}{file_path.suffix}"
                    number += 1
                next_number[key] = number
                used.add(arc.casefold())
                zf.write(file_path, arcname=arc)
        size = tmp_path.stat().st_size
        if size > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise ValueError(f"打包后的压缩包超过上限 {limit_mb}MB")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, final_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path, size, safe


def validate_image_path(path_str, *, base_dir=DEFAULT_BASE_DIR, allowed_roots=DEFAULT_ALLOWED_ROOTS):
    resolved, size = resolve_allowed_file(
        path_str, base_dir=base_dir, allowed_roots=allowed_roots, max_bytes=MAX_IMAGE_BYTES,
    )
    if resolved.suffix.lower() not in IMAGE_SUFFIXES:
        raise ValueError(f"图片仅支持 png/jpg/jpeg/webp/gif，当前文件为：{resolved.name}")
    detected = _detect_image_format(resolved)
    if detected is None:
        raise ValueError(f"文件内容不是有效的图片格式：{resolved.name}")
    return {
        "source": resolved,
        "displayName": _safe_filename(resolved.name),
        "bytes": size,
        "format": detected,
    }


def stage_image(validated, *, share_host=DEFAULT_SHARE_HOST, share_container=DEFAULT_SHARE_CONTAINER):
    staged = _stage_copy(validated["source"], validated["displayName"], share_host)
    container_base = share_container.rstrip("/")
    return {
        "displayName": validated["displayName"],
        "bytes": validated["bytes"],
        "format": validated["format"],
        "stagedName": f"{STAGING}/{staged.name}",
        "containerFile": f"file://{container_base}/{STAGING}/{staged.name}",
    }


def validate_file_paths(paths, *, bundle_name=None, base_dir=DEFAULT_BASE_DIR,
                        allowed_roots=DEFAULT_ALLOWED_ROOTS):
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("请提供至少一个文件路径")
    if len(paths) > MAX_BUNDLE_FILES:
        raise ValueError(f"单次最多发送 {MAX_BUNDLE_FILES} 个文件")
    resolved_files = []
    total_bytes = 0
    for item in paths:
        resolved, size = resolve_allowed_file(
            item, base_dir=base_dir, allowed_roots=allowed_roots, max_bytes=MAX_FILE_BYTES,
        )
        total_bytes += size
        if total_bytes > MAX_FILE_BYTES:
            limit_mb = MAX_FILE_BYTES // (1024 * 1024)
            raise ValueError(f"文件合计超过上限 {limit_mb}MB")
        resolved_files.append(resolved)

    bundled = len(resolved_files) > 1
    if bundled:
        if bundle_name is not None:
            if not isinstance(bundle_name, str) or not bundle_name.strip():
                raise ValueError("bundleName 需要非空文件名")
            display = _safe_filename(bundle_name)
            if not display.lower().endswith(".zip"):
                display = _safe_filename(display + ".zip")
        else:
            stamp = datetime.now().strftime("%Y%m%d-%H%M")
            display = f"助手文件包-{stamp}-{len(resolved_files)}个.zip"
    else:
        display = _safe_filename(resolved_files[0].name)

    return {
        "sources": resolved_files,
        "displayName": display,
        "bytes": total_bytes,
        "bundled": bundled,
        "fileCount": len(resolved_files),
    }


def stage_files(validated, *, share_host=DEFAULT_SHARE_HOST, share_container=DEFAULT_SHARE_CONTAINER):
    container_base = share_container.rstrip("/")
    if validated["bundled"]:
        staged, size, display = _stage_zip(validated["sources"], validated["displayName"], share_host)
    else:
        staged = _stage_copy(validated["sources"][0], validated["displayName"], share_host)
        size = validated["bytes"]
        display = validated["displayName"]
    return {
        "displayName": display,
        "bytes": size,
        "bundled": validated["bundled"],
        "fileCount": validated["fileCount"],
        "stagedName": f"{STAGING}/{staged.name}",
        "containerPath": f"{container_base}/{STAGING}/{staged.name}",
    }
