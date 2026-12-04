from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from threadcache.httpd import Handler, Server


class QuietHandler(Handler):
    def log_message(self, format, *args):
        pass


class Client:
    def __init__(self, server):
        self.base = 'http://127.0.0.1:' + str(server.server_port)

    def ask(self, path, body=None, expected=200):
        data = None if body is None else json.dumps(body).encode('utf-8')
        request = Request(self.base + path, data=data, headers={'Content-Type': 'application/json'})
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            content = response.read()
            if response.status != expected:
                raise RuntimeError(f'{path} HTTP {response.status}, 预期 {expected}: {content!r}')
            if response.headers.get_content_type() == 'application/json':
                return json.loads(content)
            return content.decode('utf-8')

    def demo(self, name='trace', mode='start', settings=None):
        payload = {'id': name, 'mode': mode}
        if settings is not None:
            payload['settings'] = settings
        return self.ask('/api/demo', payload, 201)

    def create(self, settings, name='custom', expected=201):
        return self.ask('/api/runs', {'id': name, 'settings': settings}, expected)

    def change(self, run, command, expected=200):
        return self.ask(f"/api/runs/{run['id']}/commands",
                        {'revision': run['revision'], 'command': command}, expected)

    def events(self, run, after=0, limit=100):
        return self.ask(f"/api/runs/{run['id']}/events?after={after}&limit={limit}")

    def archive(self, run):
        return self.ask(f"/api/runs/{run['id']}/archive")


@contextmanager
def running(database=None):
    with TemporaryDirectory(prefix='threadcache-') as directory:
        with Server(('127.0.0.1', 0), database or Path(directory) / 'runs.sqlite3') as server:
            server.RequestHandlerClass = QuietHandler
            worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
            worker.start()
            try:
                yield Client(server)
            finally:
                server.shutdown()
                worker.join(timeout=2)
