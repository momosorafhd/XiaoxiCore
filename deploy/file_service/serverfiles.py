"""Owner-authenticated app proxy to a fixed, peer-UID authenticated Unix reader."""
import http.client
import json
from pathlib import PurePosixPath
import socket
from urllib.parse import urlencode
from .security import Problem

READER_SOCKET='/run/xixi-file-reader/files.sock'
ERRORS={'protected_path','missing_path','unsafe_path','read_only','preview_too_large','preview_requires_utf8','preview_type_forbidden','file_changed','not_a_file','not_a_directory','invalid_offset'}

class Connection(http.client.HTTPConnection):
    def __init__(self,path):
        super().__init__('localhost',timeout=30);self.socket_path=path
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);self.sock.settimeout(self.timeout);self.sock.connect(self.socket_path)

class Download:
    def __init__(self,response,connection):self.response,self.connection=response,connection
    def read(self,size=-1):return self.response.read(None if size<0 else size)
    def close(self):
        try:self.response.close()
        finally:self.connection.close()

class ServerFiles:
    def __init__(self,path=READER_SOCKET):
        if path!=READER_SOCKET:raise Problem('invalid_reader_socket')
        self.path=path
    def request(self,route,path,offset=None):
        if not isinstance(path,str) or len(path)>4096:raise Problem('unsafe_path')
        query={'path':path}
        if offset is not None:query['offset']=offset
        connection=Connection(self.path)
        try:
            connection.request('GET',route+'?'+urlencode(query),headers={'Host':'localhost'})
            response=connection.getresponse()
            if response.status!=200:
                raw=response.read(4096);value=json.loads(raw);code=value.get('error')
                raise Problem(code if code in ERRORS else 'reader_unavailable',response.status if code in ERRORS else 503)
            return response,connection
        except Problem:connection.close();raise
        except Exception:connection.close();raise Problem('reader_unavailable',503) from None
    def json(self,route,path,offset=None):
        response,connection=self.request(route,path,offset)
        try:
            raw=response.read(2*1024*1024+1)
            if len(raw)>2*1024*1024:raise ValueError()
            result=json.loads(raw)
            if not isinstance(result,dict):raise ValueError()
            return result
        except Exception:raise Problem('reader_unavailable',503) from None
        finally:response.close();connection.close()
    def list_dir(self,path='',offset=0):return self.json('/list',path,offset)
    def preview(self,path):return self.json('/content',path)
    def open_file(self,path):
        response,connection=self.request('/download',path)
        try:
            size=int(response.getheader('Content-Length','-1'))
            if size<0:raise ValueError()
            meta={'name':PurePosixPath(path).name,'size':size,'writable':False}
            return meta,Download(response,connection)
        except Exception:response.close();connection.close();raise Problem('reader_unavailable',503) from None
