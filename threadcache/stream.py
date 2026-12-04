"""事件订阅：持久游标追历史 + 有界扇出实时推送。

订阅入口是 ``GET /api/runs/<name>/stream``（``text/event-stream``）：

1. 连接先注册到 :class:`EventHub` 的有界每订阅队列，再对 SQLite 操作日志
   重建出的确定性事件时间线做一次一致快照，把 ``after`` 之后的事件逐条回放；
2. 回放水位之后，泵出队列中的实时事件。队列里可能混有快照前后重叠的事件，
   按事件序号 ``seq`` 去重（``seq <= 回放水位`` 跳过），因此历史切到实时
   既不缺口也不重复；
3. 每个订阅的队列容量有上限。慢消费者导致队列满时，生产端只做
   ``put_nowait`` 并累计丢弃、置溢出标记，绝不阻塞命令提交；泵随后发送
   ``resync`` 控制帧并关闭连接，客户端用自己最后处理的游标重连，由持久
   记录补齐。

事件序号即 SSE 的 ``id``；重连可使用 ``?after=<seq>`` 或标准的
``Last-Event-ID`` 请求头。
"""

from collections import deque
from itertools import count
import queue
import socket
import threading
import time
from urllib.parse import parse_qs

from .codec import encode
from .fields import IDENTIFIER, identifier
from .faults import Problem

DEFAULT_STREAM_CAPACITY = 64
HEARTBEAT_SECONDS = 15.0
RETRY_MS = 1000

_STREAM_SEGMENTS = ('', 'api', 'runs')


def stream_run_name(path):
    """返回流式订阅路径中的运行编号；不是该入口时返回 None。"""
    segments = path.split('/')
    if segments[:3] == list(_STREAM_SEGMENTS) and len(segments) == 5 and segments[4] == 'stream':
        return segments[3]
    return None


def _strict_int(value, label):
    if not isinstance(value, str) or not value.lstrip('-').isdigit():
        raise Problem('query', f'{label}必须是整数事件游标', 400)
    try:
        return int(value)
    except ValueError as exc:
        raise Problem('query', f'{label}必须是整数事件游标', 400) from exc


def parse_stream_query(handler, query):
    try:
        raw = parse_qs(query, keep_blank_values=True, max_num_fields=8, strict_parsing=True)
    except ValueError as exc:
        raise Problem('query', '订阅查询参数格式无效', 400) from exc
    allowed = {'after', 'label', 'capacity'}
    if set(raw) - allowed or any(len(values) != 1 for values in raw.values()):
        raise Problem('query', '订阅仅接受单值整数 after、capacity 与 label', 400)
    after = 0
    if 'after' in raw:
        after = _strict_int(raw['after'][0], 'after')
    last_event_id = handler.headers.get('Last-Event-ID')
    if last_event_id is not None and last_event_id.strip():
        # EventSource 自动重连时带回最后收到的事件 id，以它为准续读。
        after = _strict_int(last_event_id.strip(), 'Last-Event-ID')
    label = raw.get('label', [''])[0]
    if label and not IDENTIFIER.fullmatch(label):
        raise Problem('query', 'label 应为 1 至 32 位小写字母、数字、下划线或连字符', 400)
    capacity = None
    if 'capacity' in raw:
        capacity = _strict_int(raw['capacity'][0], 'capacity')
        if not 1 <= capacity <= 4096:
            raise Problem('query', 'capacity 须在 1 至 4096 之间', 400)
    return after, label, capacity


class Subscription:
    """一个订阅连接的有界出站队列与可观察统计。"""

    def __init__(self, sid, run, after, label, capacity):
        self.id = sid
        self.run = run
        self.label = label
        self.attach_after = after
        self.capacity = capacity
        self.queue = queue.Queue(maxsize=capacity)
        self.started = time.monotonic()
        self.accepted = 0
        self.delivered = 0
        self.dropped = 0
        self.high_water = 0
        self.last_seq = after
        self.overflow = False
        self.close_reason = None

    def public(self):
        return {
            'id': self.id,
            'run': self.run,
            'label': self.label,
            'state': 'overflow' if self.overflow else 'live',
            'attach_after': self.attach_after,
            'last_seq': self.last_seq,
            'queued': self.queue.qsize(),
            'capacity': self.capacity,
            'high_water': self.high_water,
            'accepted': self.accepted,
            'delivered': self.delivered,
            'dropped': self.dropped,
            'overflow': self.overflow,
            'close_reason': self.close_reason,
            'connected_ms': max(0, int((time.monotonic() - self.started) * 1000)),
        }


class EventHub:
    """按运行编号扇出新事件；发布路径永不阻塞、永不抛错到命令线程。

    已结束的订阅（含因积压溢出而 resync 的订阅）会保留最近若干条统计记录，
    使积压上限与丢弃量在连接注销后仍可通过统计入口观察。
    """

    RECENT_LIMIT = 32

    def __init__(self, capacity=DEFAULT_STREAM_CAPACITY):
        self.capacity = capacity
        self._lock = threading.Lock()
        self._subscriptions = {}
        self._recent = deque(maxlen=self.RECENT_LIMIT)
        self._ids = count(1)

    def attach(self, run, after, label='', capacity=None):
        sid = f'sub-{next(self._ids)}'
        sub = Subscription(sid, run, after, label or sid, capacity or self.capacity)
        with self._lock:
            self._subscriptions[sid] = sub
        return sub

    def detach(self, sub, reason=None):
        if reason is not None:
            sub.close_reason = reason
        with self._lock:
            if self._subscriptions.pop(sub.id, None) is not None:
                record = sub.public()
                record['state'] = 'overflow' if sub.overflow else 'closed'
                self._recent.append(record)

    def publish(self, run, rows):
        if not rows:
            return
        with self._lock:
            subscribers = [sub for sub in self._subscriptions.values() if sub.run == run]
        for sub in subscribers:
            for row in rows:
                try:
                    sub.queue.put_nowait(row)
                except queue.Full:
                    sub.dropped += 1
                    sub.overflow = True
                else:
                    sub.accepted += 1
                    depth = sub.queue.qsize()
                    if depth > sub.high_water:
                        sub.high_water = depth

    def stats(self, run):
        with self._lock:
            live = [sub.public() for sub in self._subscriptions.values() if sub.run == run]
            recent = [dict(record) for record in self._recent if record['run'] == run]
        return {'subscriptions': live, 'recent': list(recent)[-16:]}


def _write_frame(handler, text):
    handler.wfile.write(text.encode('utf-8'))
    handler.wfile.flush()


def _write_event(handler, row):
    _write_frame(handler, f"id: {row['seq']}\nevent: {row['kind']}\ndata: {encode(row)}\n\n")


def _write_control(handler, event, payload):
    _write_frame(handler, f'event: {event}\ndata: {encode(payload)}\n\n')


def _write_ping(handler):
    _write_frame(handler, f': ping {int(time.monotonic() * 1000)}\n\n')


def handle_stream(handler, service, parts):
    name = stream_run_name(parts.path)
    if name is None:
        raise Problem('route', '找不到该服务入口', 404)
    name = identifier(name, '运行编号')
    after, label, capacity = parse_stream_query(handler, parts.query)

    hub = service.hub
    sub = hub.attach(name, after, label, capacity=capacity)
    try:
        # 先注册再取持久快照：快照之后、注册之前不存在发布窗口。
        try:
            rows = service.timeline(name)
        except BaseException:
            hub.detach(sub)
            raise
        total = len(rows)
        if not 0 <= after <= total:
            hub.detach(sub)
            raise Problem('query', f'事件游标必须是 0 至 {total} 的整数', 422)

        sndbuf = getattr(handler.server, 'stream_sndbuf', None)
        if sndbuf:
            handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, int(sndbuf))
        # 长连接靠心跳保活，不能沿用 Handler.setup 的 10 秒套接字超时。
        handler.connection.settimeout(None)

        handler.send_response(200)
        handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('X-Accel-Buffering', 'no')
        handler.send_header('Connection', 'close')
        handler.end_headers()

        _write_control(handler, 'hello', {
            'run': name,
            'subscription': sub.id,
            'label': sub.label,
            'after': after,
            'capacity': sub.capacity,
            'snapshot_total': total,
            'retry_ms': RETRY_MS,
            'heartbeat_seconds': HEARTBEAT_SECONDS,
        })

        # 阶段一：从持久记录回放历史。游标即已处理事件数，切片下标与 seq 对齐。
        sent = after
        for row in rows[after:]:
            _write_event(handler, row)
            sent = row['seq']
            sub.delivered += 1
            sub.last_seq = sent
        _write_control(handler, 'replay-done',
                       {'run': name, 'through': sent, 'snapshot_total': total})

        # 阶段二：实时扇出。重叠序号去重；溢出则要求客户端带游标重连。
        while True:
            if sub.overflow:
                sub.close_reason = 'backlog_overflow'
                _write_control(handler, 'resync', {
                    'run': name,
                    'reason': 'backlog_overflow',
                    'after': sent,
                    'capacity': sub.capacity,
                    'queued': sub.queue.qsize(),
                    'dropped': sub.dropped,
                    'subscription': sub.id,
                    'retry_ms': RETRY_MS,
                })
                return
            try:
                row = sub.queue.get(timeout=HEARTBEAT_SECONDS)
            except queue.Empty:
                _write_ping(handler)
                continue
            if row['seq'] <= sent:
                # 该事件已在持久快照回放中送达（注册与快照之间的重叠）。
                continue
            _write_event(handler, row)
            sent = row['seq']
            sub.delivered += 1
            sub.last_seq = sent
    finally:
        hub.detach(sub)
