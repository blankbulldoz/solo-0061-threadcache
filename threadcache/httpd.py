import logging
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import webassets
from .codec import decode, encode
from .faults import Problem
from .routes import route_request
from .service import Service
from .store import Store
from .stream import DEFAULT_STREAM_CAPACITY, handle_stream, stream_run_name

BODY_LIMIT = 256 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = 'Threadcache/1'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def _respond(self, status, data, mime='application/json; charset=utf-8'):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _json(self, status, body):
        self._respond(status, encode(body).encode('utf-8'))

    def _body(self):
        if self.headers.get_content_type() != 'application/json':
            raise Problem('content_type', '请使用 application/json 提交', 415)
        if self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length', [])) != 1:
            raise Problem('body_length', '请提供唯一的 Content-Length', 411)
        try:
            length = int(self.headers['Content-Length'])
        except ValueError as exc:
            raise Problem('body_length', '请求长度无效', 400) from exc
        if length <= 0 or length > BODY_LIMIT:
            raise Problem('body_length', '请求内容为空或超出 256 KiB', 413)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Problem('body_length', '请求内容未传输完整', 400)
        return decode(raw)

    def _handle(self):
        try:
            method = 'GET' if self.command == 'HEAD' else self.command
            if method == 'GET':
                asset = webassets.read(self.path.partition('?')[0])
                if asset is not None:
                    data, mime = asset
                    self._respond(200, data, mime)
                    return
                parts = urlsplit(self.path)
                if self.command == 'GET' and stream_run_name(parts.path) is not None:
                    handle_stream(self, self.server.service, parts)
                    return
            body = self._body() if method == 'POST' else None
            status, result = route_request(self.server.service, method, self.path, body)
            self._json(status, result)
        except Problem as exc:
            self._json(exc.status, exc.body())
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self._json(503, {'error': 'busy', 'message': '运行记录正在写入，请稍后刷新'})
            else:
                logging.exception('SQLite operation failed')
                self._json(500, {'error': 'storage', 'message': '无法读取运行记录'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle


class Server(ThreadingHTTPServer):
    def __init__(self, address, database, stream_capacity=DEFAULT_STREAM_CAPACITY, stream_sndbuf=None):
        self.stream_sndbuf = stream_sndbuf
        self.service = Service(Store(database), stream_capacity=stream_capacity)
        super().__init__(address, Handler)
