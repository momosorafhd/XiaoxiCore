"""Forward owner-authorized file operations to the filesystem worker."""
import http.client
import socket
from urllib.parse import quote

from flask import Response
from xixi_core.platform.errors import PlatformError


class LocalConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=300)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Plugin:
    @staticmethod
    def validate_config(config):
        if config:
            raise ValueError("文件根目录由文件服务管理")

    def start(self, context):
        self.validate_config(context.config)
        self.socket_path = "/run/xixi-core-files.sock"
        context.services.provide("files.gateway", self)

    def status(self):
        return {"page": "/files", "transport": "unix"}

    def stop(self):
        pass

    def forward(self, req):
        req.max_content_length = 8 * 1024 * 1024 + 256 * 1024
        body = req.get_data(cache=False) if req.method in {"POST", "PUT", "DELETE"} else None
        headers = {"Content-Type": req.content_type} if req.content_type else {}
        target = quote(req.path, safe="/")
        if req.query_string:
            target += "?" + req.query_string.decode("ascii")
        conn = LocalConnection(self.socket_path)
        try:
            conn.request(req.method, target, body=body, headers=headers)
            upstream = conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise PlatformError("files_unavailable", "文件服务暂时无法连接。", 503) from None

        def close():
            upstream.close()
            conn.close()

        def stream():
            try:
                while chunk := upstream.read(128 * 1024):
                    yield chunk
            finally:
                close()

        headers = [(key, value) for key, value in upstream.getheaders()
                   if key.lower() in {"content-type", "content-length", "content-disposition", "retry-after"}]
        response = Response(stream(), status=upstream.status, headers=headers)
        response.call_on_close(close)
        return response
