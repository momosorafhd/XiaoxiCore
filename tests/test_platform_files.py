"""The owner console, Unix forwarding and original file operations in one temporary fixture."""
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "packages/xixi-core"), str(ROOT / "deploy")]
from xixi_core.platform.app import CoreApp
from xixi_core.platform.auth import AuthStore
from xixi_core.platform.http import create_app
from file_service.worker import FileStore, QuietHandler
from file_service.routes import create_app as worker_app
from werkzeug.serving import make_server

ORIGIN = "http://127.0.0.1:18910"


@unittest.skipUnless(os.name == "posix", "Unix socket and filesystem ACL integration")
class FilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cfg = root / "core.json"
        cfg.write_text(json.dumps({"plugins_dir":str(ROOT / "plugins"), "http":{"host":"127.0.0.1","port":18910},
            "modules":{"files":{"enabled":True,"config":{}},"console":{"enabled":True,"config":{}}}}))
        self.live = os.environ.get("XIXI_FILES_TEST_SOCKET") == "/run/xixi-core-files.sock"
        if not self.live:
            for name in ("shared", "uploads", "workspace", "workspace/dsh", "workspace/codex"):
                (root/name).mkdir()
            with closing(sqlite3.connect(root/"admin.sqlite3")) as db:
                db.executescript("CREATE TABLE files (id TEXT PRIMARY KEY,name TEXT,size INTEGER,sha256 TEXT,at REAL);"
                                 "CREATE TABLE audit (id INTEGER PRIMARY KEY,at REAL,action TEXT,outcome TEXT,target TEXT);")
            settings = SimpleNamespace(state_dir=root,files_dir=root/"uploads",default_file_root="shared",
                file_roots=[{"id":n,"name":n,"display_path":str(root/n),"path":str(root/n),
                             "writable_prefixes":[""] if n=="shared" else ["dsh","codex"]} for n in ("shared","workspace")],
                max_upload_bytes=0,server_files_socket=None)
            sock = str(root/"worker.sock")
            service = make_server("unix://"+sock, 0, worker_app(settings,FileStore(root/"admin.sqlite3")),
                                  threaded=True,request_handler=QuietHandler)
            thread = threading.Thread(target=service.serve_forever,daemon=True)
            thread.start()
            self.addCleanup(service.server_close)
            self.addCleanup(service.shutdown)
        auth = root/"data";auth.mkdir()
        pw = uuid.uuid4().hex
        AuthStore.initialize(auth/"owner.auth.json",password=pw)
        self.core = CoreApp(cfg,auth)
        self.addCleanup(self.core.close)
        self.core.start()
        if not self.live:
            namespace = self.core.manager.loader.namespace("files")
            mod = sys.modules[namespace+".plugin"]
            connection = mod.LocalConnection
            mock = patch.object(mod,"LocalConnection",lambda _: connection(sock))
            mock.start()
            self.addCleanup(mock.stop)
        self.client = create_app(self.core).test_client()
        self.assertEqual(self.call("/files").status_code,303)
        self.assertEqual(self.call("/v1/file-roots").status_code,401)
        self.csrf = self.call("/v1/session").json["csrf"]
        self.csrf = self.call("/v1/login","POST",{"password":pw}).json["csrf"]

    def call(self,path,method="GET",value=None,**kwargs):
        headers = {"Origin":ORIGIN,"X-CSRF-Token":getattr(self,"csrf","")}
        if isinstance(value, bytes):
            kwargs.update(data=value,content_type="application/octet-stream")
        elif value is not None:
            kwargs["json"]=value
        return self.client.open(path,method=method,headers=headers,base_url=ORIGIN,**kwargs)

    def ok(self,path,method="GET",value=None,**kwargs):
        res = self.call(path,method,value,**kwargs)
        self.assertIn(res.status_code,(200,201),str(res.json) if res.is_json else res.status)
        return res

    def test_file_page_and_file_lifecycle(self):
        folder = "core-file-check-"+uuid.uuid4().hex
        file = folder+"/sample.txt"
        def where(path):
            return "?"+urlencode({"root":"shared","path":path})
        def upload(name,value):
            u=self.ok("/v1/file-uploads","POST",{"root":"shared","path":name,"total_size":len(value)}).json["upload_id"]
            endpoint="/v1/file-uploads/"+u
            for off in range(0,len(value),8*1024*1024):
                chunk=value[off:off+8*1024*1024]
                self.ok(endpoint+"/chunks?offset="+str(off),"PUT",chunk)
            self.assertEqual(self.ok(endpoint).json["offset"],len(value))
            self.assertEqual(self.ok(endpoint+"/finish","POST",{}).json["sha256"],hashlib.sha256(value).hexdigest())
        self.assertIn(b"file-upload",self.ok("/files").data)
        self.assertIn(b"/files",self.ok("/").data)
        self.ok("/static/files.js");self.ok("/static/file-embed.css")
        roots={x["id"]:x for x in self.ok("/v1/file-roots").json["roots"]}
        self.assertEqual(roots["workspace"]["writable_prefixes"],["dsh","codex"])
        self.assertEqual(self.ok("/v1/file-tree?root=legacy").json["root_id"],"legacy")
        if self.live:
            self.assertIn("server",roots)
            self.ok("/v1/file-tree?root=server&path=")
            self.ok("/v1/file-tree?root=workspace&path=")
            self.assertEqual(self.call("/v1/file-tree?root=server&path=srv/example/private").status_code,403)
        self.assertEqual(self.call("/v1/file-tree/mkdir","POST",{"root":"workspace","path":folder}).status_code,403)
        self.assertEqual(self.client.post("/v1/file-tree/mkdir",base_url=ORIGIN,
            headers={"Origin":ORIGIN},json={"root":"shared","path":folder}).status_code,403)
        self.ok("/v1/file-tree/mkdir","POST",{"root":"shared","path":folder})
        payload="群聊切换后的文件页验证".encode()
        upload(file,payload)
        preview=self.ok("/v1/file-tree/content"+where(file)).json
        self.assertEqual(preview["text"].encode(),payload)
        self.ok("/v1/file-tree/content","PUT",{"root":"shared","path":file,"new_name":"copy.txt",
                                              "expected_sha256":preview["sha256"],"content":"可编辑副本"})
        self.ok("/v1/file-tree/rename","POST",{"root":"shared","path":folder+"/copy.txt","new_name":"renamed.txt"})
        self.assertEqual(self.ok("/v1/file-tree/download"+where(file)).data,payload)
        upload(folder+"/chunked.bin",b"A"*(8*1024*1024)+b"tail")
        temp=self.ok("/v1/file-uploads","POST",{"root":"shared","path":folder+"/cancel","total_size":1}).json["upload_id"]
        self.ok("/v1/file-uploads/"+temp,"DELETE",{})
        z=self.ok("/v1/file-tree/archive"+where(folder))
        with zipfile.ZipFile(io.BytesIO(z.data)) as archive:
            self.assertTrue(any(p.endswith("/sample.txt") or p=="sample.txt" for p in archive.namelist()))
        rows=self.ok("/v1/file-tree"+where("")).json["items"]
        item=next(x for x in rows if x["name"]==folder)
        result=self.ok("/v1/file-tree/trash","POST",{"root":"shared","path":"",
                      "entries":[{"name":folder,"revision":item["revision"]}]}).json
        self.assertFalse(result["failed"])
        self.assertNotIn(folder,[x["name"] for x in self.ok("/v1/file-tree"+where("")).json["items"]])
        trash = "/v1/file-tree/trash"
        top = next(row for row in self.ok(trash).json["items"]
                   if row["batch"] == result["batch"] and row["name"] == folder)
        self.assertEqual(top["original"], folder)
        query = "?" + urlencode({"batch": top["batch"], "path": folder})
        self.assertIn("sample.txt", [r["name"] for r in self.ok(trash+query).json["items"]])
        query = "?" + urlencode({"batch": top["batch"], "path": file})
        self.assertEqual(self.ok(trash+"-download"+query).data, self.ok(trash+"-preview"+query).json["text"].encode())
        self.assertIn(b"purge-confirm", self.ok("/files/trash").data)
        selection = {k: top[k] for k in ("batch", "name", "revision")}
        self.assertTrue(self.ok(trash+"-purge", "POST", {"entries":[{**selection,"revision":"0"*64}]}).json["failed"])
        self.assertEqual(self.ok(trash+"-purge", "POST", {"entries":[selection]}).json["deleted"],
                         [{"batch": top["batch"], "name":folder}])
        self.assertFalse(any(r["batch"] == top["batch"] for r in self.ok(trash).json["items"]))
        self.assertEqual(self.call(trash+"-preview"+query).status_code,404)

    def test_original_inbox(self):
        if self.live:
            self.skipTest("旧收件使用隔离文件库验收")
        data=b"old-inbox"
        r=self.ok("/v1/files","POST",data={"file":(io.BytesIO(data),"inbox.txt")})
        uri="/v1/files/"+r.json["id"]
        self.assertEqual(self.ok(uri+"/preview").json["content"],"old-inbox")
        self.assertEqual(self.ok(uri+"/download").data,data)
