"""The original file API behind a local Unix socket owned by Core."""
import hashlib
import hmac
import os
import shutil
import time
import uuid
from pathlib import Path
from tempfile import TemporaryFile
from threading import BoundedSemaphore

from flask import Flask, jsonify, request, send_file
from werkzeug.exceptions import HTTPException

from .filetree import ARCHIVE_DISK_RESERVE, CHUNK, FileTree
from .security import Problem, exact, file_id, no_links, open_regular, ordinary_filename
from .serverfiles import ServerFiles
from .trash import RecycleBin

MAX_PREVIEW_BYTES = 256 * 1024


def create_app(settings, store, server_reader=None):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = CHUNK + 256 * 1024
    tree = FileTree(store, settings.file_roots, settings.default_file_root, settings.max_upload_bytes)
    trash = RecycleBin(tree)
    server_tree = server_reader
    if server_tree is None and settings.server_files_socket:
        server_tree = ServerFiles(settings.server_files_socket)

    @app.errorhandler(Problem)
    def known_error(error):
        response = jsonify(error=error.code)
        response.status_code = error.status
        if error.status == 429:
            response.headers["Retry-After"] = "900"
        return response

    @app.errorhandler(Exception)
    def unexpected_error(error):
        # Never interpolate exception text, request data, filenames or traceback.
        code = error.code if isinstance(error, HTTPException) else 500
        return jsonify(error="request_rejected" if code < 500 else "internal_error"), code

    def body():
        if request.content_length is None or request.content_length > 1024 * 1024:
            raise Problem("json_body_too_large", 413)
        if not request.is_json:
            raise Problem("json_required", 415)
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise Problem("invalid_json")
        return value

    @app.get("/v1/files")
    def files():
        with store.db() as db:
            rows = db.execute("SELECT * FROM files ORDER BY at DESC LIMIT 1000").fetchall()
        return jsonify(items=[dict(row) for row in rows], scope="managed_uploads_only")

    @app.post("/v1/files")
    def upload():
        if not request.mimetype == "multipart/form-data" or set(request.files) != {"file"} or len(request.files.getlist("file")) != 1 or request.form:
            raise Problem("invalid_upload")
        uploaded = request.files["file"]
        name = ordinary_filename(uploaded.filename)
        object_id = uuid.uuid4().hex
        no_links(settings.files_dir)
        path = settings.files_dir / (object_id + ".data")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        digest, size = hashlib.sha256(), 0
        try:
            with os.fdopen(fd, "wb") as output:
                while chunk := uploaded.stream.read(65536):
                    size += len(chunk)
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            with store.db(write=True) as db:
                db.execute("INSERT INTO files VALUES(?,?,?,?,?)", (object_id, name, size, digest.hexdigest(), time.time()))
                store.audit(db, "file_received", target=object_id)
        except BaseException:
            # Only this invocation's freshly and exclusively created leaf.
            path.unlink(missing_ok=True)
            raise
        return jsonify(id=object_id, name=name, size=size, sha256=digest.hexdigest()), 201

    def checked_file(identifier):
        file_id(identifier)
        with store.db() as db:
            row = db.execute("SELECT * FROM files WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise Problem("file_not_found", 404)
        ordinary_filename(row["name"])
        stream = open_regular(settings.files_dir / (identifier + ".data"))
        digest, size = hashlib.sha256(), 0
        try:
            while chunk := stream.read(65536):
                size += len(chunk)
                digest.update(chunk)
            if row["size"] != size or not hmac.compare_digest(row["sha256"], digest.hexdigest()):
                raise Problem("file_integrity_mismatch", 409)
            stream.seek(0)
            return dict(row), stream
        except BaseException:
            stream.close()
            raise

    @app.get("/v1/files/<identifier>/preview")
    def preview(identifier):
        row, stream = checked_file(identifier)
        with stream:
            if Path(row["name"]).suffix.lower() not in {".txt", ".md", ".json", ".csv", ".tsv", ".yaml", ".yml"}:
                raise Problem("preview_type_forbidden", 415)
            if row["size"] > MAX_PREVIEW_BYTES:
                raise Problem("preview_too_large", 413)
            try:
                content = stream.read().decode("utf-8")
            except UnicodeDecodeError:
                raise Problem("preview_requires_utf8", 415) from None
        return jsonify(id=identifier, name=row["name"], content=content, sha256=row["sha256"])

    @app.get("/v1/files/<identifier>/download")
    def download(identifier):
        row, stream = checked_file(identifier)
        try:
            response = send_file(stream, mimetype="application/octet-stream", as_attachment=True, download_name=row["name"], conditional=False, etag=False, max_age=0)
            response.content_length = row["size"]
            response.call_on_close(stream.close)
            return response
        except BaseException:
            stream.close()
            raise

    def require_tree():
        if tree is None:
            raise Problem("file_roots_not_configured",409)
        return tree

    def file_audit(action, identity=""):
        with store.db(write=True) as db:
            store.audit(db,action,target=identity)

    @app.get("/v1/file-roots")
    def file_roots():
        result=tree.get_roots() if tree else {"default_root":"legacy","roots":[]}
        if server_tree is not None:result['roots'].append({'id':'server','name':'服务器 /','display_path':'/','writable_prefixes':[]})
        result["roots"].append({"id":"legacy","name":"原收件","display_path":"原收件（保持原记录）","writable_prefixes":[]})
        result["chunk_bytes"]=CHUNK
        result["max_upload_bytes"]=settings.max_upload_bytes
        return jsonify(result)

    @app.get("/v1/file-tree")
    def file_tree():
        root=request.args.get("root",settings.default_file_root if tree else "legacy")
        path=request.args.get("path","")
        if root=='server':
            if server_tree is None:raise Problem('root_not_found',404)
            try:offset=int(request.args.get('offset','0'))
            except ValueError:raise Problem('invalid_offset') from None
            return jsonify(server_tree.list_dir(path,offset))
        if root=="legacy":
            if path:
                raise Problem("unsafe_path")
            with store.db() as db:
                rows=db.execute("SELECT * FROM files ORDER BY at DESC LIMIT 1000").fetchall()
            return jsonify(root_id="legacy",path="",items=[{"name":r["name"],"path":r["id"],"legacy_id":r["id"],"type":"file","size":r["size"],"modified":r["at"],"writable":False} for r in rows])
        return jsonify(require_tree().list_dir(root,path))

    @app.get("/v1/file-tree/content")
    def tree_preview():
        if request.args.get('root')=='server':
            if server_tree is None:raise Problem('root_not_found',404)
            return jsonify(server_tree.preview(request.args.get('path','')))
        return jsonify(require_tree().preview(request.args.get("root"),request.args.get("path","")))

    @app.get("/v1/file-tree/download")
    def tree_download():
        if request.args.get('root')=='server':
            if server_tree is None:raise Problem('root_not_found',404)
            meta,stream=server_tree.open_file(request.args.get('path',''))
        else:meta,stream=require_tree().open_file(request.args.get("root"),request.args.get("path",""))
        try:
            response=send_file(stream,mimetype="application/octet-stream",as_attachment=True,download_name=meta["name"],conditional=False,etag=False,max_age=0)
            response.content_length=meta["size"]
            response.call_on_close(stream.close)
            return response
        except BaseException:
            stream.close()
            raise

    archive_slot = BoundedSemaphore(1)

    @app.get("/v1/file-tree/archive")
    def tree_archive():
        root = request.args.get("root")
        if root in {"server", "legacy"}:
            raise Problem("root_not_found", 404)
        file_tree = require_tree()
        if not archive_slot.acquire(blocking=False):
            raise Problem("archive_busy", 429)
        stream = None
        try:
            free = shutil.disk_usage(settings.state_dir).free - ARCHIVE_DISK_RESERVE
            if free <= 0:
                raise Problem("insufficient_space", 507)
            stream = TemporaryFile(dir=settings.state_dir)
            name = file_tree.write_zip(root, request.args.get("path", ""), stream, free)
            length = stream.tell()
            stream.seek(0)
            response = send_file(
                stream, mimetype="application/zip", as_attachment=True, download_name=name,
                conditional=False, etag=False, max_age=0,
            )
            response.content_length = length
            # Keep the slot until the response closes, including interrupted downloads.
            response.direct_passthrough = False
            response.call_on_close(archive_slot.release)
            return response
        except BaseException:
            try:
                if stream is not None:
                    stream.close()
            finally:
                archive_slot.release()
            raise

    @app.put("/v1/file-tree/content")
    def tree_write():
        data=exact(body(),("root","path","content","expected_sha256","new_name"))
        if data['root']=='server':raise Problem('read_only',403)
        result=require_tree().write_text(data["root"],data["path"],data["content"],data["expected_sha256"],data["new_name"])
        file_audit("tree_text_copy_saved")
        return jsonify(result)

    @app.post("/v1/file-tree/mkdir")
    def tree_mkdir():
        data=exact(body(),("root","path"))
        if data['root']=='server':raise Problem('read_only',403)
        result=require_tree().mkdir(data["root"],data["path"])
        file_audit("tree_directory_created")
        return jsonify(result)

    @app.post("/v1/file-tree/rename")
    def tree_rename():
        data=exact(body(),("root","path","new_name"))
        if data['root']=='server':raise Problem('read_only',403)
        result=require_tree().rename(data["root"],data["path"],data["new_name"])
        file_audit("tree_entry_renamed")
        return jsonify(result)

    @app.post("/v1/file-uploads")
    def begin_upload():
        data=exact(body(),("root","path","total_size"))
        if data['root']=='server':raise Problem('read_only',403)
        return jsonify(require_tree().begin_upload(data["root"],data["path"],data["total_size"])),201

    @app.get("/v1/file-tree/trash")
    def trash_list():
        return jsonify(trash.list(request.args.get("batch"), request.args.get("path", "")))

    @app.get("/v1/file-tree/trash-preview")
    def trash_preview():
        return jsonify(trash.preview(request.args.get("batch"), request.args.get("path")))

    @app.get("/v1/file-tree/trash-download")
    def trash_download():
        name, stream = trash.open_file(request.args.get("batch"), request.args.get("path"))
        try:
            response = send_file(stream, mimetype="application/octet-stream", as_attachment=True,
                                 download_name=name, conditional=False, etag=False, max_age=0)
            response.call_on_close(stream.close)
            return response
        except BaseException:
            stream.close()
            raise

    @app.post("/v1/file-tree/trash-purge")
    def trash_purge():
        data = exact(body(), ("entries",))
        result = trash.purge(data["entries"])
        if result["deleted"]:
            file_audit("trash_entries_purged", str(len(result["deleted"])))
        return jsonify(result)

    @app.post("/v1/file-tree/trash")
    def tree_trash():
        data = exact(body(), ("root", "path", "entries"))
        result = require_tree().trash_entries(data["root"], data["path"], data["entries"])
        if result["batch"]:
            file_audit("tree_entries_trashed", result["batch"])
        return jsonify(result)

    @app.get("/v1/file-uploads/<identity>")
    def upload_status(identity):
        return jsonify(require_tree().upload_status(identity))

    @app.put("/v1/file-uploads/<identity>/chunks")
    def upload_chunk(identity):
        if request.mimetype!="application/octet-stream" or request.content_length is None:
            raise Problem("invalid_chunk")
        try:
            offset=int(request.args.get("offset",""))
        except ValueError:
            raise Problem("invalid_offset") from None
        return jsonify(require_tree().append_chunk(identity,offset,request.stream,request.content_length))

    @app.post("/v1/file-uploads/<identity>/finish")
    def finish_upload(identity):
        exact(body(),())
        result=require_tree().finish_upload(identity)
        file_audit("tree_upload_completed",identity)
        return jsonify(result)

    @app.delete("/v1/file-uploads/<identity>")
    def cancel_upload(identity):
        exact(body(),())
        result=require_tree().cancel_upload(identity)
        file_audit("tree_upload_cancelled",identity)
        return jsonify(result)

    return app
