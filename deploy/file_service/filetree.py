from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import uuid
from zipfile import ZIP64_LIMIT, ZIP_DEFLATED, ZipFile
from contextlib import contextmanager
from threading import Lock

from .security import Problem, no_links

CHUNK = 8 * 1024 * 1024
PREVIEW = 256 * 1024
RESERVE = 64 * 1024 * 1024
ARCHIVE_MAX_BYTES = 2 * 1024**3
ARCHIVE_MAX_ENTRIES = 10_000
ARCHIVE_DISK_RESERVE = 512 * 1024**2
TRASH_DIRECTORY = '.xixi-trash'


def entry_revision(info):
    identity = f'{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}'
    return hashlib.sha256(identity.encode('ascii')).hexdigest()


def tree_filename(value):
    """Allow ordinary project names while refusing hidden and sensitive artifacts."""
    if not isinstance(value, str) or not 1 <= len(value) <= 160:
        raise Problem('unsafe_filename')
    if value in {'.', '..'} or value.startswith('.') or value.rstrip('. ') != value:
        raise Problem('unsafe_filename')
    if any(c in value for c in '/\\:<>"|?*') or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Problem('unsafe_filename')
    stem = value.split('.')[0].upper()
    if stem in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        raise Problem('unsafe_filename')
    lower = value.lower()
    base = lower[:-4] if lower.endswith(('-wal', '-shm')) else lower
    if base.endswith(('.key', '.pem', '.p12', '.pfx', '.db', '.sqlite', '.sqlite3')) or lower in {
        'auth.json', 'credential.json', 'credentials.json', 'secret.json', 'secrets.json',
        'password', 'password.txt', 'id_rsa', 'id_ed25519',
    }:
        raise Problem('protected_filename')
    return value


class FileTree:
    """Configured roots only. POSIX uses no-follow directory descriptors; Windows is a controlled-fixture fallback."""
    def __init__(self, store, roots, default_root='shared', max_upload_bytes=0):
        self.store, self.default_root, self.max_upload_bytes = store, default_root, max_upload_bytes
        self.roots = {r['id']: {**r, 'path': Path(r['path']).absolute(), 'writable_prefixes': list(r['writable_prefixes'])} for r in roots}
        if default_root not in self.roots or len(self.roots) != len(roots):
            raise ValueError('invalid roots')
        self.disk_usage = shutil.disk_usage
        self.upload_start_lock = Lock()
        self.ensure_schema()

    def ensure_schema(self):
        with self.store.db(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS file_uploads(
                id TEXT PRIMARY KEY, root_id TEXT NOT NULL, path TEXT NOT NULL,
                temp TEXT NOT NULL, total INTEGER NOT NULL, offset INTEGER NOT NULL,
                status TEXT NOT NULL, sha256 TEXT, result TEXT, device TEXT NOT NULL, inode TEXT NOT NULL)''')

    def get_roots(self):
        return {'default_root': self.default_root, 'roots': [{k: r[k] for k in ('id','name','display_path','writable_prefixes')} for r in self.roots.values()]}

    def _root(self, root_id):
        try: return self.roots[root_id or self.default_root]
        except (KeyError, TypeError): raise Problem('root_not_found', 404) from None

    def _parts(self, path, empty=True):
        if not isinstance(path, str) or len(path) > 4096 or path.startswith('/') or '\\' in path:
            raise Problem('unsafe_path')
        if path == '' and empty: return []
        parts = path.split('/')
        for part in parts: tree_filename(part)
        return parts

    def _writable(self, root, parts, root_itself=False):
        path = '/'.join(parts)
        return any((p == '' and bool(parts)) or (path.startswith(p + '/') or (root_itself and path == p)) for p in root['writable_prefixes'])

    def _require_write(self, root, parts, allow_prefix=False):
        if not self._writable(root, parts, allow_prefix): raise Problem('read_only', 403)

    @contextmanager
    def _dir(self, root, parts):
        path = root['path']
        no_links(path)
        if os.name == 'posix':
            fds = []
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                fds.append(fd)
                for name in parts:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    fds.append(fd)
            except OSError as exc:
                for opened in reversed(fds): os.close(opened)
                raise Problem('unsafe_or_missing_path', 404) from exc
            try:
                yield fd, path.joinpath(*parts)
            finally:
                for fd in reversed(fds): os.close(fd)
        else:
            path = path.joinpath(*parts)
            no_links(path)
            if not path.is_dir(): raise Problem('unsafe_or_missing_path', 404)
            yield None, path

    def _stat(self, fd, parent, name):
        s = os.stat(name, dir_fd=fd, follow_symlinks=False) if fd is not None else (parent / name).lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s, 'st_file_attributes', 0) & 0x400 or (stat.S_ISREG(s.st_mode) and s.st_nlink != 1):
            raise Problem('links_forbidden')
        if not (stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode)): raise Problem('unsafe_file')
        return s

    def _open(self, fd, parent, name, flags, mode=0o600):
        flags |= getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        return os.open(name if fd is not None else parent / name, flags, mode, dir_fd=fd) if fd is not None else os.open(parent / name, flags, mode)

    def _unlink(self, fd, parent, name):
        if fd is None: os.unlink(parent / name)
        else: os.unlink(name, dir_fd=fd)

    def _meta(self, root, parts, s):
        item = {'name': parts[-1] if parts else '', 'path': '/'.join(parts), 'type': 'directory' if stat.S_ISDIR(s.st_mode) else 'file', 'size': s.st_size, 'modified': s.st_mtime, 'writable': self._writable(root, parts)}
        if root['id'] == 'shared':
            item['revision'] = entry_revision(s)
        return item

    def list_dir(self, root_id=None, path=''):
        root, parts = self._root(root_id), self._parts(path)
        items = []
        with self._dir(root, parts) as (fd, parent):
            for name in os.listdir(fd if fd is not None else parent):
                try:
                    tree_filename(name)
                    s = self._stat(fd, parent, name)
                    items.append(self._meta(root, parts + [name], s))
                except (Problem, OSError): continue
        return {'root_id': root['id'], 'path': '/'.join(parts), 'items': sorted(items, key=lambda i: (i['type'] != 'directory', i['name'].casefold()))}

    def open_file(self, root_id, path):
        root, parts = self._root(root_id), self._parts(path, False)
        with self._dir(root, parts[:-1]) as (fd, parent):
            try:
                before = self._stat(fd, parent, parts[-1])
                if not stat.S_ISREG(before.st_mode): raise Problem('not_file')
                handle = self._open(fd, parent, parts[-1], os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
                s = os.fstat(handle)
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or (s.st_dev, s.st_ino) != (before.st_dev, before.st_ino):
                    os.close(handle); raise Problem('file_changed', 409)
                return self._meta(root, parts, s), os.fdopen(handle, 'rb')
            except FileNotFoundError: raise Problem('file_not_found', 404) from None

    def write_zip(self, root_id, path, destination, available_bytes):
        root = self._root(root_id)
        parts = self._parts(path, empty=False)
        prefix_length = path.rfind('/') + 1
        pending = [(path, True)]
        entries = 1
        total = 0
        with ZipFile(destination, 'w', compression=ZIP_DEFLATED, compresslevel=1) as archive:
            while pending:
                source, is_directory = pending.pop()
                member = source[prefix_length:]
                if is_directory:
                    items = self.list_dir(root['id'], source)['items']
                    entries += len(items)
                    if entries > ARCHIVE_MAX_ENTRIES:
                        raise Problem('archive_too_many_entries', 413)
                    archive.mkdir(member)
                    pending.extend((item['path'], item['type'] == 'directory') for item in reversed(items))
                    continue

                meta, stream = self.open_file(root['id'], source)
                with stream:
                    size = meta['size']
                    total += size
                    if total > ARCHIVE_MAX_BYTES:
                        raise Problem('archive_too_large', 413)
                    if total > available_bytes:
                        raise Problem('insufficient_space', 507)
                    with archive.open(member, 'w', force_zip64=size * 1.05 > ZIP64_LIMIT) as target:
                        remaining = size
                        while remaining:
                            block = stream.read(min(remaining, 1024**2))
                            if not block:
                                raise Problem('file_changed', 409)
                            target.write(block)
                            remaining -= len(block)
                        if stream.read(1):
                            raise Problem('file_changed', 409)
        return parts[-1] + '.zip'

    def preview(self, root_id, path):
        meta, stream = self.open_file(root_id, path)
        with stream: data = stream.read(PREVIEW + 1)
        if len(data) > PREVIEW: raise Problem('file_too_large', 413)
        try: value = data.decode('utf-8')
        except UnicodeDecodeError: raise Problem('not_utf8') from None
        return {**meta, 'text': value, 'sha256': hashlib.sha256(data).hexdigest()}

    def mkdir(self, root_id, path):
        root, parts = self._root(root_id), self._parts(path, False)
        self._require_write(root, parts)
        with self._dir(root, parts[:-1]) as (fd, parent):
            try:
                if fd is None: os.mkdir(parent / parts[-1])
                else: os.mkdir(parts[-1], mode=0o770, dir_fd=fd)
                return self._meta(root, parts, self._stat(fd, parent, parts[-1]))
            except FileExistsError: raise Problem('already_exists', 409) from None

    def rename(self, root_id, path, new_name):
        root, parts = self._root(root_id), self._parts(path, False)
        tree_filename(new_name)
        self._require_write(root, parts)
        target = parts[:-1] + [new_name]
        self._require_write(root, target)
        with self._dir(root, parts[:-1]) as (fd, parent):
            self._stat(fd, parent, parts[-1])
            try: self._stat(fd, parent, new_name)
            except FileNotFoundError: pass
            else: raise Problem('already_exists', 409)
            # A same-directory rename on POSIX cannot guarantee no-clobber; files use link/unlink.
            source = self._stat(fd, parent, parts[-1])
            if fd is not None and stat.S_ISREG(source.st_mode):
                try: os.link(parts[-1], new_name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError: raise Problem('already_exists', 409) from None
                self._unlink(fd, parent, parts[-1])
            elif fd is not None:
                # renameat2(RENAME_NOREPLACE) is needed for directories.
                import ctypes
                libc = ctypes.CDLL(None, use_errno=True)
                if not hasattr(libc, 'renameat2'): raise Problem('rename_unavailable', 503)
                if libc.renameat2(fd, os.fsencode(parts[-1]), fd, os.fsencode(new_name), 1):
                    err = ctypes.get_errno()
                    raise Problem('already_exists' if err == 17 else 'rename_failed', 409 if err == 17 else 500)
            else:
                try: os.rename(parent / parts[-1], parent / new_name)
                except FileExistsError: raise Problem('already_exists', 409) from None
            return self._meta(root, target, self._stat(fd, parent, new_name))

    @contextmanager
    def _trash_destination(self, root, batch, path):
        with self._dir(root, []) as (fd, parent):
            try:
                os.mkdir(TRASH_DIRECTORY if fd is not None else parent / TRASH_DIRECTORY, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
        with self._dir(root, [TRASH_DIRECTORY]) as (fd, parent):
            if fd is not None:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                    raise Problem('trash_unavailable', 503)
            os.mkdir(batch if fd is not None else parent / batch, mode=0o700, dir_fd=fd)
        with self._dir(root, [TRASH_DIRECTORY, batch]) as (fd, parent):
            manifest = self._open(fd, parent, '.origin.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(manifest, 'w', encoding='utf-8') as stream:
                json.dump({'parent': path}, stream, ensure_ascii=False)
            yield fd, parent

    def trash_entries(self, root_id, path, entries):
        if root_id != 'shared':
            raise Problem('read_only', 403)
        root, parts = self._root(root_id), self._parts(path)
        if not isinstance(entries, list) or not entries:
            raise Problem('invalid_selection')
        selected = {}
        for item in entries:
            if not isinstance(item, dict) or set(item) != {'name', 'revision'}:
                raise Problem('invalid_selection')
            name, revision = tree_filename(item['name']), item['revision']
            if name in selected or not isinstance(revision, str) or len(revision) != 64:
                raise Problem('invalid_selection')
            self._require_write(root, parts + [name])
            selected[name] = revision

        batch = uuid.uuid4().hex
        moved, failed, ready = [], [], []
        prefix = path + '/' if path else ''
        with self.upload_start_lock, self.store.db(write=True) as db, self._dir(root, parts) as (fd, parent):
            uploads = db.execute("SELECT path FROM file_uploads WHERE root_id=? AND status IN ('active','publishing')", (root_id,))
            uploading = set()
            for row in uploads:
                if row['path'].startswith(prefix):
                    child, separator, _ = row['path'][len(prefix):].partition('/')
                    if separator:
                        uploading.add(child)
            for name, revision in selected.items():
                try:
                    info = self._stat(fd, parent, name)
                    if entry_revision(info) != revision:
                        raise Problem('file_changed', 409)
                    if stat.S_ISDIR(info.st_mode) and name in uploading:
                        raise Problem('directory_uploading', 409)
                    ready.append(name)
                except Problem as exc:
                    failed.append({'name': name, 'error': exc.code})
                except OSError:
                    failed.append({'name': name, 'error': 'entry_unavailable'})
            if ready:
                with self._trash_destination(root, batch, path) as (target_fd, target):
                    for name in ready:
                        try:
                            if entry_revision(self._stat(fd, parent, name)) != selected[name]:
                                raise Problem('file_changed', 409)
                            if fd is None:
                                os.rename(parent / name, target / name)
                            else:
                                os.rename(name, name, src_dir_fd=fd, dst_dir_fd=target_fd)
                            moved.append(name)
                        except Problem as exc:
                            failed.append({'name': name, 'error': exc.code})
                        except OSError:
                            failed.append({'name': name, 'error': 'trash_move_failed'})
        return {'batch': batch if moved else None, 'moved': moved, 'failed': failed}

    def write_text(self, root_id, path, content, expected_sha256, new_name):
        if not isinstance(content, str): raise Problem('invalid_text')
        data = content.encode('utf-8')
        if len(data) > PREVIEW: raise Problem('file_too_large', 413)
        root, parts = self._root(root_id), self._parts(path, False)
        tree_filename(new_name)
        target = parts[:-1] + [new_name]
        self._require_write(root, target)
        with self.store.db(write=True):
            with self._dir(root, parts[:-1]) as (fd, parent):
                _, stream = self.open_file(root_id, path)
                with stream: current = stream.read(PREVIEW + 1)
                if len(current) > PREVIEW: raise Problem('file_too_large', 413)
                if not isinstance(expected_sha256, str) or hashlib.sha256(current).hexdigest() != expected_sha256:
                    raise Problem('revision_conflict', 409)
                temp = '.xixi-edit-' + uuid.uuid4().hex
                handle = self._open(fd, parent, temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    with os.fdopen(handle, 'wb') as f:
                        f.write(data); f.flush()
                        if os.name == 'posix': os.fchmod(f.fileno(), 0o660)
                        os.fsync(f.fileno())
                    try:
                        if fd is None: os.rename(parent / temp, parent / new_name)
                        else: os.link(temp, new_name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                    except FileExistsError: raise Problem('already_exists', 409) from None
                finally:
                    try: self._unlink(fd, parent, temp)
                    except FileNotFoundError: pass
        result = self.preview(root_id, '/'.join(target))
        return {**result, 'source_path': path, 'saved_as_copy': True}

    def _space(self, parent, needed):
        if self.disk_usage(parent).free < needed + RESERVE: raise Problem('insufficient_space', 507)

    def begin_upload(self, root_id, path, total_size):
        root, parts = self._root(root_id), self._parts(path, False)
        self._require_write(root, parts)
        if type(total_size) is not int or total_size < 0 or (self.max_upload_bytes and total_size > self.max_upload_bytes): raise Problem('invalid_upload_size', 413)
        upload_id, temp = uuid.uuid4().hex, '.xixi-upload-' + uuid.uuid4().hex + '.part'
        with self.upload_start_lock, self._dir(root, parts[:-1]) as (fd, parent):
            self._space(parent, total_size)
            try: self._stat(fd, parent, parts[-1])
            except FileNotFoundError: pass
            else: raise Problem('already_exists', 409)
            handle = self._open(fd, parent, temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            identity = os.fstat(handle)
            os.fsync(handle)
            os.close(handle)
            if fd is not None: os.fsync(fd)
            try:
                with self.store.db(write=True) as db:
                    db.execute('INSERT INTO file_uploads VALUES(?,?,?,?,?,?,?,NULL,NULL,?,?)', (upload_id, root['id'], path, temp, total_size, 0, 'active', str(identity.st_dev), str(identity.st_ino)))
            except BaseException:
                self._unlink(fd, parent, temp); raise
        return self.upload_status(upload_id)

    def _row(self, db, upload_id):
        if not isinstance(upload_id, str) or len(upload_id) != 32 or any(c not in '0123456789abcdef' for c in upload_id): raise Problem('upload_not_found', 404)
        row = db.execute('SELECT * FROM file_uploads WHERE id=?', (upload_id,)).fetchone()
        if not row: raise Problem('upload_not_found', 404)
        return dict(row)

    def _part(self, fd, parent, row, flags):
        try:
            s = self._stat(fd, parent, row['temp'])
            if not stat.S_ISREG(s.st_mode) or s.st_size < row['offset'] or (str(s.st_dev), str(s.st_ino)) != (row['device'], row['inode']): raise Problem('upload_part_changed', 409)
            # An uncommitted chunk is discarded at the last acknowledged offset.
            handle = self._open(fd, parent, row['temp'], os.O_RDWR)
            actual = os.fstat(handle)
            if actual.st_nlink != 1 or (actual.st_dev, actual.st_ino, actual.st_size) != (s.st_dev, s.st_ino, s.st_size):
                os.close(handle); raise Problem('upload_part_changed', 409)
            if actual.st_size > row['offset']:
                os.ftruncate(handle, row['offset'])
                os.fsync(handle)
            return handle
        except FileNotFoundError: raise Problem('upload_part_missing', 409) from None

    def _owned_published(self, fd, parent, name, row, allowed_links):
        try:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False) if fd is not None else (parent / name).lstat()
            if (not stat.S_ISREG(s.st_mode) or getattr(s, 'st_file_attributes', 0) & 0x400 or
                    s.st_nlink not in allowed_links or s.st_size != row['total'] or
                    (str(s.st_dev), str(s.st_ino)) != (row['device'], row['inode'])):
                raise Problem('upload_publication_conflict', 409)
            handle = self._open(fd, parent, name, os.O_RDONLY)
            with os.fdopen(handle, 'rb') as f:
                actual = os.fstat(f.fileno())
                if (actual.st_dev, actual.st_ino, actual.st_size, actual.st_nlink) != (s.st_dev, s.st_ino, s.st_size, s.st_nlink):
                    raise Problem('upload_publication_conflict', 409)
                digest = hashlib.sha256()
                for block in iter(lambda: f.read(1024 * 1024), b''): digest.update(block)
            if digest.hexdigest() != row['sha256']: raise Problem('upload_publication_conflict', 409)
        except FileNotFoundError:
            raise Problem('upload_publication_missing', 409) from None

    def _published_identity(self, fd, parent, name, row):
        """Prove ownership after publication; content may already have changed."""
        def inspect(entry, expected_links):
            try:
                info = os.stat(entry, dir_fd=fd, follow_symlinks=False) if fd is not None else (parent / entry).lstat()
                if (not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400 or
                    info.st_nlink != expected_links or
                    (str(info.st_dev), str(info.st_ino)) != (row['device'], row['inode'])):
                    raise Problem('upload_publication_conflict', 409)
                handle = self._open(fd, parent, entry, os.O_RDONLY)
                try:
                    actual = os.fstat(handle)
                    if (actual.st_dev, actual.st_ino, actual.st_nlink) != (info.st_dev, info.st_ino, info.st_nlink):
                        raise Problem('upload_publication_conflict', 409)
                finally: os.close(handle)
            except FileNotFoundError: raise Problem('upload_publication_missing', 409) from None
        inspect(name, 2 if fd is not None else 1)
        if fd is not None:
            try: inspect(row['temp'], 2)
            except Problem as exc:
                if exc.code == 'upload_publication_missing': raise Problem('upload_publication_conflict', 409) from None
                raise

    def _cleanup_published_part(self, row):
        if os.name != 'posix': return
        root, parts = self._root(row['root_id']), self._parts(row['path'], False)
        if not row['temp'].startswith('.xixi-upload-') or not row['temp'].endswith('.part') or '/' in row['temp'] or '\\' in row['temp']:
            raise Problem('upload_publication_conflict', 409)
        with self._dir(root, parts[:-1]) as (fd, parent):
            try:
                temp = os.stat(row['temp'], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError: return
            try:
                target = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError: raise Problem('upload_publication_conflict', 409) from None
            identity = (row['device'], row['inode'])
            if (not stat.S_ISREG(temp.st_mode) or not stat.S_ISREG(target.st_mode) or
                (str(temp.st_dev), str(temp.st_ino)) != identity or
                (str(target.st_dev), str(target.st_ino)) != identity or
                temp.st_nlink != 2 or target.st_nlink != 2):
                raise Problem('upload_publication_conflict', 409)
            self._unlink(fd, parent, row['temp'])
            os.fsync(fd)

    def upload_status(self, upload_id):
        with self.store.db() as db: row = self._row(db, upload_id)
        return {'upload_id': row['id'], 'root_id': row['root_id'], 'path': row['path'], 'total_size': row['total'], 'offset': row['offset'], 'status': row['status'], **({'receipt': json.loads(row['result'])} if row['result'] else {})}

    def append_chunk(self, upload_id, offset, stream, content_length):
        if type(offset) is not int or type(content_length) is not int or content_length < 1 or content_length > CHUNK: raise Problem('invalid_chunk', 413)
        with self.store.db(write=True) as db:
            row = self._row(db, upload_id)
            if row['status'] != 'active': raise Problem('upload_not_active', 409)
            if offset != row['offset'] or offset + content_length > row['total']: raise Problem('offset_conflict', 409)
            root, parts = self._root(row['root_id']), self._parts(row['path'], False)
            self._require_write(root, parts)
            with self._dir(root, parts[:-1]) as (fd, parent):
                self._space(parent, content_length)
                handle = self._part(fd, parent, row, os.O_RDWR)
                try:
                    with os.fdopen(handle, 'r+b') as f:
                        f.seek(offset)
                        try:
                            left = content_length
                            while left:
                                block = stream.read(min(left, 1024 * 1024))
                                if not block or len(block) > left: raise Problem('chunk_length_mismatch')
                                f.write(block); left -= len(block)
                            if stream.read(1): raise Problem('chunk_length_mismatch')
                            f.flush(); os.fsync(f.fileno())
                        except BaseException:
                            f.truncate(offset); f.flush(); raise
                    db.execute('UPDATE file_uploads SET offset=? WHERE id=?', (offset + content_length, upload_id))
                except BaseException: raise
        return self.upload_status(upload_id)

    def finish_upload(self, upload_id):
        # Persist identity, size and hash before the exclusive filesystem publish.
        with self.store.db(write=True) as db:
            row = self._row(db, upload_id)
            if row['status'] == 'active':
                if row['offset'] != row['total']: raise Problem('upload_incomplete', 409)
                root, parts = self._root(row['root_id']), self._parts(row['path'], False)
                self._require_write(root, parts)
                with self._dir(root, parts[:-1]) as (fd, parent):
                    handle = self._part(fd, parent, row, os.O_RDWR)
                    with os.fdopen(handle, 'rb') as f:
                        digest = hashlib.sha256()
                        for block in iter(lambda: f.read(1024 * 1024), b''): digest.update(block)
                        if os.name == 'posix': os.fchmod(f.fileno(), 0o660)
                        os.fsync(f.fileno())
                    result = {'root_id': root['id'], 'path': row['path'], 'size': row['total'], 'sha256': digest.hexdigest()}
                    db.execute("UPDATE file_uploads SET status='publishing',sha256=?,result=? WHERE id=?", (result['sha256'], json.dumps(result), upload_id))
            elif row['status'] not in ('publishing', 'complete'):
                raise Problem('upload_not_active', 409)

        with self.store.db(write=True) as db:
            row = self._row(db, upload_id)
            if row['status'] == 'publishing':
                root, parts = self._root(row['root_id']), self._parts(row['path'], False)
                self._require_write(root, parts)
                with self._dir(root, parts[:-1]) as (fd, parent):
                    # The receipt describes the upload snapshot; after publication
                    # other writers may legitimately change the destination.
                    try:
                        self._published_identity(fd, parent, parts[-1], row)
                    except Problem as exc:
                        if exc.code != 'upload_publication_missing': raise
                        self._owned_published(fd, parent, row['temp'], row, (1,))
                        try:
                            if fd is None: os.rename(parent / row['temp'], parent / parts[-1])
                            else: os.link(row['temp'], parts[-1], src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                        except FileExistsError: raise Problem('upload_publication_conflict', 409) from None
                        if fd is not None: os.fsync(fd)
                        self._published_identity(fd, parent, parts[-1], row)
                    db.execute("UPDATE file_uploads SET status='complete' WHERE id=?", (upload_id,))
            elif row['status'] != 'complete': raise Problem('upload_not_active', 409)
            result = json.loads(row['result'])
        # Cleanup is retried after a crash, without touching the published target.
        self._cleanup_published_part(row)
        return result

    def cancel_upload(self, upload_id):
        with self.store.db(write=True) as db:
            row = self._row(db, upload_id)
            if row['status'] == 'cancelled': return {'cancelled': True}
            if row['status'] != 'active': raise Problem('upload_not_active', 409)
            root, parts = self._root(row['root_id']), self._parts(row['path'], False)
            with self._dir(root, parts[:-1]) as (fd, parent):
                handle = self._part(fd, parent, row, os.O_RDONLY)
                os.close(handle)
                self._unlink(fd, parent, row['temp'])
                db.execute("UPDATE file_uploads SET status='cancelled' WHERE id=?", (upload_id,))
        return {'cancelled': True}
