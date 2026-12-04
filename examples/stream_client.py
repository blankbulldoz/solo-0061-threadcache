"""可复用的弦栈事件订阅客户端，也是手工复现用的命令行订阅器。

库用法::

    from examples.stream_client import StreamSubscriber

    sub = StreamSubscriber('http://127.0.0.1:8761', 'duet', after=0, label='page-1')
    sub.start()
    sub.wait_until(lambda s: any(r['kind'] == 'completed' for r in s.rows), 10)
    print([(r['seq'], r['kind']) for r in s.rows])
    sub.close()

命令行（另一个终端里运行服务后）::

    python3 -m examples.stream_client --base http://127.0.0.1:8761 --run duet --after 0
    python3 -m examples.stream_client --base http://127.0.0.1:8761 --run duet --after 12 --slow 0.1

curl 等价入口::

    curl -N 'http://127.0.0.1:8761/api/runs/duet/stream?after=0'
    curl -N -H 'Last-Event-ID: 12' 'http://127.0.0.1:8761/api/runs/duet/stream'

客户端在 ``resync`` 控制帧或连接中断后，用自己最后处理的事件序号重连，
服务端从持久记录回放补齐；已收到的序号不会重复。
"""

import argparse
import http.client
import json
import socket
import threading
import time
from urllib.parse import quote, urlsplit

TERMINAL_KINDS = frozenset({'completed', 'cancelled', 'expired'})


class _RawLineReader:
    """在原始套接字上按行读取；每次最多 recv 256 字节，避免大块读前冲
    把内核背压掩盖掉（慢读场景专用）。"""

    def __init__(self, sock):
        self.sock = sock
        self._buffer = b''

    def readline(self):
        while b'\n' not in self._buffer:
            try:
                chunk = self.sock.recv(256)
            except OSError:
                return b''
            if not chunk:
                line, self._buffer = self._buffer, b''
                return line
            self._buffer += chunk
        index = self._buffer.index(b'\n') + 1
        line = self._buffer[:index]
        self._buffer = self._buffer[index:]
        return line


class StreamSubscriber:
    def __init__(self, base, run, *, after=0, label='subscriber', read_delay=0.0,
                 rcvbuf=None, reconnect_delay=0.05, raw=False, capacity=None):
        self.base = base.rstrip('/')
        self.run = run
        self.label = label
        self.read_delay = read_delay
        self.rcvbuf = rcvbuf
        self.reconnect_delay = reconnect_delay
        self.raw = raw
        self.capacity = capacity

        self.cursor = after
        self.start_after = after
        self.rows = []
        self.controls = []
        self.errors = []
        self.reconnects = 0
        self.resyncs = 0
        self.sub_id = None

        self._cond = threading.Condition()
        self._gate = threading.Event()
        self._gate.set()
        self._stop = threading.Event()
        self._thread = None
        self._conn = None
        self._sock = None
        self.hello = threading.Event()

    # ---- 生命周期 ---------------------------------------------------------

    def start(self):
        if self._thread is not None:
            raise RuntimeError('订阅器已经启动')
        self._thread = threading.Thread(target=self._serve, name=f'sse-{self.label}', daemon=True)
        self._thread.start()
        return self

    def close(self):
        self._stop.set()
        self._gate.set()  # 解除暂停，让读取线程能走到停止检查
        sock = self._sock
        if sock is not None:
            # shutdown 能唤醒另一个线程中阻塞的 recv/readline；仅 close 做不到。
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2)

    def pause_reading(self):
        """停止从套接字读取下一帧（模拟读得很慢/页面挂起）。"""
        self._gate.clear()

    def resume_reading(self):
        self._gate.set()

    # ---- 观察与等待 -------------------------------------------------------

    def wait_until(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            while time.monotonic() < deadline:
                if predicate(self):
                    return True
                self._cond.wait(max(0.001, deadline - time.monotonic()))
            return predicate(self)

    def wait_terminal(self, request_ids, timeout=10.0):
        wanted = set(request_ids)

        def reached(sub):
            ended = {row.get('request') for row in sub.rows
                     if row['kind'] in TERMINAL_KINDS and row.get('request') in wanted}
            return wanted <= ended

        return self.wait_until(reached, timeout)

    def seq_list(self):
        with self._cond:
            return [row['seq'] for row in self.rows]

    def per_request(self):
        """按请求汇总逐条词元与终止边界（基于已收到的数据帧）。"""
        tokens = {}
        terminals = {}
        with self._cond:
            rows = list(self.rows)
        for row in rows:
            request = row.get('request')
            if row['kind'] == 'decode':
                tokens.setdefault(request, []).append(
                    (row['seq'], row['draw'], row['token'], row.get('piece', '')))
            elif row['kind'] in TERMINAL_KINDS:
                terminals[request] = {
                    'seq': row['seq'], 'kind': row['kind'], 'reason': row.get('reason'),
                    'output': list(row.get('output', [])),
                }
        return tokens, terminals

    # ---- 内部：连接与帧解析 ----------------------------------------------

    def _record(self, **item):
        with self._cond:
            self.errors.append(item)
            self._cond.notify_all()

    def _dispatch(self, event, frame_id, data):
        payload = json.loads(data)
        reconnect = False
        with self._cond:
            if event == 'hello':
                self.controls.append(('hello', payload))
                self.sub_id = payload.get('subscription')
                self.hello.set()
            elif event in ('replay-done', 'resync'):
                self.controls.append((event, payload))
                if event == 'resync':
                    self.resyncs += 1
                    reconnect = True
            else:
                self.rows.append(payload)
                self.cursor = payload['seq']
            self._cond.notify_all()
        if self.read_delay:
            time.sleep(self.read_delay)
        return reconnect

    def _read_frames(self, response):
        event = None
        frame_id = None
        data_lines = []
        while not self._stop.is_set():
            self._gate.wait()
            if self._stop.is_set():
                return
            line = response.readline()
            if line == b'':
                return  # 对端关闭（EOF），由外层按游标重连
            line = line.rstrip(b'\r\n').decode('utf-8', errors='replace')
            if line == '':
                if data_lines:
                    if self._dispatch(event or 'message', frame_id, '\n'.join(data_lines)):
                        return  # 收到 resync：立即带游标重连
                event = None
                frame_id = None
                data_lines = []
                continue
            if line.startswith(':'):
                continue  # SSE 注释/心跳
            field, separator, value = line.partition(':')
            if separator and value.startswith(' '):
                value = value[1:]
            if field == 'event':
                event = value
            elif field == 'data':
                data_lines.append(value)
            elif field == 'id':
                frame_id = value

    def _serve(self):
        parts = urlsplit(self.base)
        host = parts.hostname or '127.0.0.1'
        port = parts.port or 80
        while not self._stop.is_set():
            conn = None
            try:
                path = f'/api/runs/{quote(self.run, safe="-_")}/stream?after={self.cursor}'
                if self.label:
                    path += '&label=' + quote(self.label, safe='-_.')
                if self.capacity:
                    path += f'&capacity={int(self.capacity)}'
                headers = {'Accept': 'text/event-stream'}
                if self.raw:
                    conn = socket.create_connection((host, port))
                    if self.rcvbuf:
                        try:
                            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
                        except OSError:
                            pass
                    self._conn = conn
                    self._sock = conn
                    request = (f'GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n'
                               + ''.join(f'{key}: {value}\r\n' for key, value in headers.items())
                               + 'Connection: close\r\n\r\n')
                    conn.sendall(request.encode('utf-8'))
                    reader = _RawLineReader(conn)
                    status_line = reader.readline()
                    if not status_line.startswith(b'HTTP/'):
                        raise OSError(f'无效的 HTTP 响应：{status_line!r}')
                    status = int(status_line.split()[1])
                    while True:
                        header_line = reader.readline()
                        if header_line in (b'\r\n', b'\n', b'', None):
                            break
                    if status != 200:
                        body = reader.readline() or b''
                        self._record(kind='http_error', status=status, body=body.decode('utf-8', 'replace'))
                        if self._stop.wait(self.reconnect_delay):
                            break
                        self.reconnects += 1
                        continue
                    self._read_frames(reader)
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=None)
                    conn.connect()
                    if self.rcvbuf and conn.sock is not None:
                        try:
                            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf)
                        except OSError:
                            pass
                    self._conn = conn
                    self._sock = conn.sock
                    conn.request('GET', path, headers=headers)
                    response = conn.getresponse()
                    if response.status != 200:
                        body = response.read(4096).decode('utf-8', errors='replace')
                        self._record(kind='http_error', status=response.status, body=body)
                        if self._stop.wait(self.reconnect_delay):
                            break
                        self.reconnects += 1
                        continue
                    self._read_frames(response)
            except Exception as exc:  # 订阅线程不能因单帧异常而静默退出
                if self._stop.is_set():
                    break
                self._record(kind='connection_error', error=repr(exc))
            finally:
                self._conn = None
                self._sock = None
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
            if self._stop.is_set():
                break
            self.reconnects += 1
            if self._stop.wait(self.reconnect_delay):
                break


def main(argv=None):
    parser = argparse.ArgumentParser(description='订阅弦栈运行的 SSE 词元与终止事件')
    parser.add_argument('--base', default='http://127.0.0.1:8761')
    parser.add_argument('--run', required=True, help='运行编号')
    parser.add_argument('--after', type=int, default=0, help='最后处理的事件游标（默认 0）')
    parser.add_argument('--label', default='cli-subscriber')
    parser.add_argument('--slow', type=float, default=0.0, help='每个事件处理后的秒数（模拟慢读）')
    parser.add_argument('--capacity', type=int, default=None, help='请求的每订阅积压上限（1..4096）')
    args = parser.parse_args(argv)

    sub = StreamSubscriber(args.base, args.run, after=args.after, label=args.label,
                           read_delay=args.slow, capacity=args.capacity)
    sub.start()
    try:
        sub.hello.wait(timeout=5)
        print(f'已连接 {args.base}/api/runs/{args.run}/stream after={args.after} '
              f'订阅号={sub.sub_id}（Ctrl+C 结束）', flush=True)
        seen_rows = 0
        seen_controls = 0
        while True:
            time.sleep(0.2)
            with sub._cond:
                new_rows = list(sub.rows[seen_rows:])
                new_controls = list(sub.controls[seen_controls:])
                seen_rows = len(sub.rows)
                seen_controls = len(sub.controls)
            for row in new_rows:
                if row['kind'] == 'decode':
                    print(f"#{row['seq']:>4} tick={row['tick']:<3} decode "
                          f"{row['request']} draw={row['draw']} token={row['token']} "
                          f"piece={row.get('piece', '')!r}", flush=True)
                elif row['kind'] in TERMINAL_KINDS:
                    print(f"#{row['seq']:>4} tick={row['tick']:<3} {row['kind']} "
                          f"{row['request']} reason={row.get('reason')} output={row.get('output')}",
                          flush=True)
                else:
                    print(f"#{row['seq']:>4} tick={row['tick']:<3} {row['kind']} "
                          f"{row.get('request', '')}", flush=True)
            for name, payload in new_controls:
                print(f'  [control] {name}: {json.dumps(payload, ensure_ascii=False)}', flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        sub.close()
        print(f'结束：收到 {len(sub.rows)} 条数据事件，重连 {sub.reconnects} 次，'
              f'resync {sub.resyncs} 次，错误 {len(sub.errors)} 个', flush=True)


if __name__ == '__main__':
    main()
