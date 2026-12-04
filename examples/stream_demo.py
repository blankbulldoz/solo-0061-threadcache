"""订阅复现场景：追历史、边生成边收、慢读积压上限与持久补齐。

一条命令跑完整场（临时 SQLite + 随机端口的真实 HTTP 服务，无需手起服务）::

    python3 -m examples.stream_demo

场景里有两个订阅客户端和一个驱动：

* ``catch-up-a``：运行已有 6 条历史事件时从 ``after=0`` 订阅；驱动随后按拍
  推进两个交错请求。它收齐全部 42 条事件，历史回放与实时扇出的接缝靠事件
  序号去重，断言没有任何重复或缺口。
* ``slow-b``：同样从 ``after=0`` 订阅但读得很慢，并在处理最初 3 条历史后
  暂停读取；驱动在它暂停期间用一条 ``advance steps:8`` 让两个活动请求连跑
  8 轮——该命令提交后一次性扇出 24 个事件。B 显式请求 ``capacity=8`` 的
  有界队列（A 用服务端默认 64），统计接口的 live/recent 可观察到
  ``high_water=capacity=8``、``dropped>0``、``overflow=true`` 与
  ``close_reason=backlog_overflow``；命令 POST 本身只做非阻塞入队，全部
  及时完成。随后 B 恢复读取，收到 ``resync`` 后用自己最后处理的游标重连，
  从 SQLite 持久记录补齐缺失事件。
* 另有 ``drop-c`` 见证“意外断开”后带游标重连，以及重启进程后用同一数据库
  按游标补齐。

两个请求：``alpha`` 温度 0.7 采样，与 ``beta`` 共享同一整页前缀并在同一轮
里交错解码；``beta`` 在第 11 步后被操作员撤销，以 ``cancelled/operator``
结束并保留 10 个已生成词元；``alpha`` 随后解码到 12 词元配额，以
``completed/limit`` 结束。最终逐条比对两个订阅者与 REST 持久事件日志
（共 42 条事件）中的词元序列和终止边界。
"""

import argparse
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from threadcache.httpd import Server

from .client import Client, QuietHandler
from .stream_client import TERMINAL_KINDS, StreamSubscriber

RUN = 'duet'
SERVER_CAPACITY = 64           # 服务端默认每订阅队列上限（A 使用）
CAPACITY = 8                   # 慢客户端 B 显式请求的小上限
STREAM_SNDBUF = 1024
SLOW_RCVBUF = 1024
FINAL_TOTAL = 42               # 确定性调度的事件总数（脚本会用 REST 日志复核）

SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 32, 'lanes': 2, 'token_budget': 5}
ALPHA = {'kind': 'submit', 'request': {
    'id': 'alpha', 'prompt': [1, 2, 3, 4], 'limit': 12, 'patience': 64,
    'temperature': 0.7, 'seed': 2024}}
BETA = {'kind': 'submit', 'request': {
    'id': 'beta', 'prompt': [1, 2, 3, 4], 'limit': 20, 'patience': 64,
    'temperature': 0.0, 'seed': 7}}
CANCEL_BETA = {'kind': 'cancel', 'id': 'beta'}
BIG_BURST = {'kind': 'advance', 'steps': 8}   # ticks 4..11：两个活动请求每轮各解码一次
FINISH_ALPHA = {'kind': 'advance', 'steps': 2}  # ticks 12..13：alpha 达到 12 词元配额


class ScenarioFailure(AssertionError):
    pass


class Report:
    def __init__(self, verbose):
        self.verbose = verbose
        self.checks = []

    def log(self, text=''):
        if self.verbose:
            print(text, flush=True)

    def check(self, condition, name, detail=''):
        self.checks.append((bool(condition), name, detail))
        if self.verbose:
            mark = '✓' if condition else '✗'
            line = f'  [{mark}] {name}'
            if detail:
                line += f' — {detail}'
            print(line, flush=True)
        if not condition:
            raise ScenarioFailure(f'校验失败：{name} {detail}')

    def summary(self):
        passed = sum(1 for ok, _, _ in self.checks if ok)
        return f'订阅场景 {passed}/{len(self.checks)} 项校验通过'


def start_server(database, capacity=SERVER_CAPACITY, sndbuf=STREAM_SNDBUF):
    server = Server(('127.0.0.1', 0), database,
                    stream_capacity=capacity, stream_sndbuf=sndbuf)
    server.RequestHandlerClass = QuietHandler
    worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
    worker.start()
    return server, worker, Client(server)


def stop_server(server, worker):
    server.shutdown()
    worker.join(timeout=3)
    server.server_close()


def command(client, revision, body, label, latencies):
    started = time.perf_counter()
    snapshot = client.ask(f'/api/runs/{RUN}/commands',
                          {'revision': revision, 'command': body})
    elapsed_ms = (time.perf_counter() - started) * 1000
    latencies.append((label, elapsed_ms))
    return snapshot['revision']


def wait_overflow_record(client, timeout=8.0):
    """轮询统计入口，等待 slow-b 的溢出订阅进入 recent 留存记录。"""
    deadline = time.monotonic() + timeout
    best = None
    while time.monotonic() < deadline:
        stats = client.ask(f'/api/runs/{RUN}/subscriptions')
        for record in stats.get('recent', []):
            if record.get('label') == 'slow-b':
                if best is None or (record['high_water'], record['dropped']) > \
                        (best['high_water'], best['dropped']):
                    best = dict(record)
        for live in stats.get('subscriptions', []):
            if live.get('label') == 'slow-b' and live.get('overflow'):
                best = dict(live)
        if best is not None and best.get('dropped', 0) >= 1 and best.get('overflow'):
            return best
        time.sleep(0.02)
    return best


def truth_parts(rows):
    tokens = {}
    terminals = {}
    order = []
    for row in rows:
        if row['kind'] == 'decode':
            tokens.setdefault(row['request'], []).append(
                (row['seq'], row['draw'], row['token'], row.get('piece', '')))
            order.append(row)
        elif row['kind'] in TERMINAL_KINDS:
            terminals[row['request']] = row
    return tokens, terminals, order


def subscriber_parts(sub):
    return truth_parts(sub.rows)


def format_tokens(token_list):
    return ' '.join(f'{seq}:{piece or token}/{token}' for seq, _draw, token, piece in token_list)


def run_scenario(verbose=True):
    report = Report(verbose)
    log = report.log
    latencies = []

    with TemporaryDirectory(prefix='stream-repro-') as directory:
        database = Path(directory) / 'runs.sqlite3'

        # ---- 阶段 0：真实 HTTP 服务，小队列上限与小发送缓冲 ---------------
        server, worker, client = start_server(database)
        base = f'http://127.0.0.1:{server.server_port}'
        log('=' * 72)
        log('弦栈订阅复现场景')
        log(f'  服务地址        {base}（临时 SQLite：{database}）')
        log(f'  积压上限        服务端默认 {SERVER_CAPACITY} 事件/订阅（A 使用）；'
            f'慢客户端 B 显式请求 capacity={CAPACITY}（统计接口 live/recent 可观察）')
        log(f'  背压缓冲        服务端 SO_SNDBUF={STREAM_SNDBUF}，慢客户端 SO_RCVBUF={SLOW_RCVBUF}')
        log(f'  手动连接        curl -N "{base}/api/runs/{RUN}/stream?after=0"')
        log('=' * 72)

        server_stopped = False
        try:
            # ---- 阶段 1：建运行、提交两个交错请求、预热一步 ----------------
            created = client.ask('/api/runs', {'id': RUN, 'settings': SETTINGS}, expected=201)
            revision = created['revision']
            report.check(revision == 0 and created['event_count'] == 1,
                         '创建运行后只有 opened 一条事件', f'revision={revision}')

            revision = command(client, revision, ALPHA, 'submit alpha', latencies)
            revision = command(client, revision, BETA, 'submit beta', latencies)
            revision = command(client, revision, {'kind': 'advance', 'steps': 1},
                               'tick1 接纳与共享前缀预填', latencies)
            report.check(revision == 3, '三条写操作后操作游标为 3', f'revision={revision}')
            warm = client.ask(f'/api/runs/{RUN}/events?after=0&limit=200')
            report.check(warm['total'] == 6, '预热留下 6 条持久事件（旧游标起点）',
                         f"total={warm['total']}")

            # ---- 阶段 2：客户端 A 从旧游标 after=0 订阅 -------------------
            log('\n[阶段 2] 客户端 A（catch-up-a）从 after=0 订阅，准备追历史')
            a = StreamSubscriber(base, RUN, after=0, label='catch-up-a',
                                 read_delay=0.0).start()
            report.check(a.hello.wait(timeout=5), 'A 收到 hello 并拿到订阅号',
                         f'sub={a.sub_id}')

            # ---- 阶段 3：驱动继续推进；A 在追赶期间观察到新事件 -----------
            log('[阶段 3] 驱动按拍推进 tick2/tick3，A 边追历史边收实时事件')
            revision = command(client, revision, {'kind': 'advance', 'steps': 1},
                               'tick2 双方首轮解码', latencies)
            time.sleep(0.12)
            revision = command(client, revision, {'kind': 'advance', 'steps': 1},
                               'tick3 双方第二轮解码', latencies)
            time.sleep(0.12)

            # ---- 阶段 4：客户端 B 慢速订阅并尽早暂停读取 -------------------
            log('[阶段 4] 客户端 B（slow-b）原始套接字慢读（20ms/事件、1 KiB 缓冲），'
                '处理 3 条历史后暂停 recv')
            b = StreamSubscriber(base, RUN, after=0, label='slow-b',
                                 read_delay=0.02, rcvbuf=SLOW_RCVBUF, raw=True,
                                 capacity=CAPACITY).start()
            report.check(b.hello.wait(timeout=5), 'B 收到 hello', f'sub={b.sub_id}')
            report.check(b.wait_until(lambda s: len(s.rows) >= 3, timeout=6),
                         'B 以慢速处理了最初 3 条历史事件', f'rows={len(b.rows)}')
            b_cursor_at_pause = b.cursor
            b.pause_reading()
            log(f'  B 在处理到 seq={b_cursor_at_pause} 后停止读取套接字；驱动继续连发命令制造积压')

            # ---- 阶段 5：暂停期间一个大突发越过队列上限，再落定不同终止原因 ----
            burst = [
                ('tick4-11 八步交错大突发（单命令扇出 24 事件）', BIG_BURST),
                ('cancel beta（操作员撤销，保留 10 词元）', CANCEL_BETA),
                ('tick12-13 alpha 达到十二词元配额', FINISH_ALPHA),
            ]
            for label, body in burst:
                revision = command(client, revision, body, label, latencies)
                time.sleep(0.02)
            report.check(revision == 8, '全部 8 条操作完成且无写冲突（操作游标连续）',
                         f'revision={revision}')

            # 溢出订阅注销后仍保留在统计入口的 recent 记录中，轮询拿到峰值证据
            peak = wait_overflow_record(client)
            report.check(peak is not None, '统计入口的 recent 留存了 B 的溢出订阅记录',
                         f'b.sub_id={b.sub_id}')
            if peak:
                log(f"  积压峰值观察：queued={peak['queued']}/{peak['capacity']} "
                    f"high_water={peak['high_water']} accepted={peak['accepted']} "
                    f"dropped={peak['dropped']} overflow={peak['overflow']} "
                    f"close_reason={peak.get('close_reason')}")
                report.check(peak['capacity'] == CAPACITY, '积压上限就是声明的 8 条',
                             f"capacity={peak['capacity']}")
                report.check(peak['high_water'] == CAPACITY,
                             '单命令 24 事件的大突发使积压达到可观察上限 8 条',
                             f"high_water={peak['high_water']}")
                report.check(peak['dropped'] >= 1 and peak['overflow']
                             and peak.get('close_reason') == 'backlog_overflow',
                             '满队后生产端非阻塞丢弃，订阅以 backlog_overflow 注销并等待游标重连',
                             f"dropped={peak['dropped']} reason={peak.get('close_reason')}")

            # 命令及时性：B 暂停积压窗口内的全部写操作延迟
            backlog_labels = {name for name, _ in burst}
            backlog_latencies = [ms for label, ms in latencies if label in backlog_labels]
            worst = max(backlog_latencies) if backlog_latencies else float('inf')
            slowest = sorted(latencies, key=lambda item: item[1], reverse=True)[:5]
            log('  积压窗口最慢的 5 条命令耗时（毫秒）：' +
                '，'.join(f'{label.split("（")[0]}={ms:.1f}' for label, ms in slowest))
            report.check(worst < 2000, '慢客户端积压没有拖慢命令完成（全部 HTTP 200）',
                         f'积压窗口最慢 {worst:.1f} ms，共 {len(backlog_latencies)} 条命令')

            # ---- 阶段 6：B 恢复读取 → resync → 带自己的游标重连补齐 -------
            log('\n[阶段 6] B 恢复读取：应收到 resync 并用最后处理游标重连，从持久记录补齐')
            b.resume_reading()
            report.check(b.wait_until(lambda s: s.resyncs >= 1 or s.reconnects >= 1, timeout=8),
                         'B 收到溢出 resync 或连接关闭并触发重连',
                         f'resyncs={b.resyncs} reconnects={b.reconnects}')
            report.check(b.wait_terminal(['alpha', 'beta'], timeout=12),
                         'B 重连后收齐两个请求的终止事件')
            report.check(a.wait_terminal(['alpha', 'beta'], timeout=12),
                         'A 全程收齐两个请求的终止事件')
            # 等两个订阅者都把持久后缀读完，再做序号全量核对
            report.check(a.wait_until(lambda s: bool(s.seq_list()) and s.seq_list()[-1] == FINAL_TOTAL,
                                      timeout=10), 'A 已读到最后一条事件')
            report.check(b.wait_until(lambda s: bool(s.seq_list()) and s.seq_list()[-1] == FINAL_TOTAL,
                                      timeout=15), 'B 游标重连后已补齐到最后一条事件')
            log(f'  订阅连续性：A 重连 {a.reconnects} 次/resync {a.resyncs} 次；'
                f'B 重连 {b.reconnects} 次/resync {b.resyncs} 次；'
                f'A 传输错误 {len(a.errors)} 个，B 传输错误 {len(b.errors)} 个')
            report.check(not a.errors and not b.errors, '两个订阅客户端均无传输层错误',
                         f'A={a.errors[:1]} B={b.errors[:1]}')
            report.check(a.resyncs == 0 and a.reconnects == 0,
                         '使用默认大上限的 A 全程单连接连续接收，未触发溢出',
                         f'resyncs={a.resyncs} reconnects={a.reconnects}')
            report.check(b.resyncs == 1 and b.reconnects == 1,
                         '慢 B 恰好经历一次 backlog_overflow 的 resync 与游标重连',
                         f'resyncs={b.resyncs} reconnects={b.reconnects}')

            # ---- 阶段 7：以 REST 持久事件日志为 ground truth 逐条核对 -----
            truth_page = client.ask(f'/api/runs/{RUN}/events?after=0&limit=200')
            truth = truth_page['events']
            report.check(truth_page['total'] == FINAL_TOTAL and len(truth) == FINAL_TOTAL,
                         f'持久事件日志共 {FINAL_TOTAL} 条且单页取全', f"total={truth_page['total']}")
            truth_tokens, truth_terminal, interleaved = truth_parts(truth)

            a_seqs = a.seq_list()
            b_seqs = b.seq_list()
            expected_seqs = list(range(1, FINAL_TOTAL + 1))
            report.check(a_seqs == expected_seqs,
                         f'A 收到的序号恰好是 1..{FINAL_TOTAL}：历史→实时接缝无重复无缺口',
                         f'收到 {len(a_seqs)} 条，去重后 {len(set(a_seqs))} 条')
            report.check(b_seqs == expected_seqs,
                         f'B 首连 + 游标重连拼接后序号恰好是 1..{FINAL_TOTAL}',
                         f'收到 {len(b_seqs)} 条，重连 {b.reconnects} 次，resync {b.resyncs} 次')

            # 接缝证据：replay-done 水位之后的第一条数据必须是水位 +1
            replay_markers = [payload for name, payload in a.controls if name == 'replay-done']
            if replay_markers:
                through = replay_markers[0]['through']
                before_marker = [r['seq'] for r in a.rows if r['seq'] <= through]
                after_marker = [r['seq'] for r in a.rows if r['seq'] > through]
                report.check(before_marker == list(range(1, through + 1))
                             and after_marker[:1] == [through + 1],
                             'A 的 replay-done 水位与实时首帧严丝合缝',
                             f'through={through}，实时首 seq={after_marker[0] if after_marker else None}')
                log(f'  接缝见证：回放至 seq={through}（replay-done），'
                    f'实时首帧 seq={through + 1}；重叠队列事件按 seq 去重')

            log('\n' + '=' * 72)
            log('逐条核对：两个交错请求的词元与终止边界（持久记录 vs 订阅者）')
            log('-' * 72)
            log('交错解码顺序：' + '  '.join(
                f"#{row['seq']} {row['request']}→{row.get('piece') or row['token']}"
                for row in interleaved if row['kind'] == 'decode'))
            log('-' * 72)
            for request_id in ('alpha', 'beta'):
                log(f'请求 {request_id}（不同结束原因）：')
                log(f'  持久记录  词元: {format_tokens(truth_tokens[request_id])}')
                term = truth_terminal[request_id]
                log(f"  持久记录  终止: seq={term['seq']} kind={term['kind']} "
                    f"reason={term['reason']} output={term.get('output')}")
                for name, sub in (('A 订阅 ', a), ('B 恢复后', b)):
                    tokens, terminals, _order = subscriber_parts(sub)
                    got_tokens = tokens.get(request_id, [])
                    got_term = terminals.get(request_id)
                    log(f'  {name} 词元: {format_tokens(got_tokens)}')
                    if got_term:
                        log(f"  {name} 终止: seq={got_term['seq']} kind={got_term['kind']} "
                            f"reason={got_term['reason']} output={got_term['output']}")
                    report.check(got_tokens == truth_tokens[request_id],
                                 f'{name.strip()} 的 {request_id} 逐条词元与持久记录一致',
                                 f"{len(got_tokens)}/{len(truth_tokens[request_id])} 个词元")
                    report.check(got_term is not None and
                                 (got_term['seq'], got_term['kind'], got_term['reason'],
                                  got_term['output']) ==
                                 (term['seq'], term['kind'], term['reason'], term['output']),
                                 f'{name.strip()} 的 {request_id} 终止边界一致',
                                 f"{got_term and (got_term['seq'], got_term['kind'], got_term['reason'])}")
            log('=' * 72)

            # ---- 阶段 8：意外断开见证：读到中途强关，带游标重连 ------------
            log('\n[阶段 8] 意外断开见证：C 读到 seq≈10 时强关套接字，带最后游标重连')
            c = StreamSubscriber(base, RUN, after=4, label='drop-c',
                                read_delay=0.005, rcvbuf=STREAM_SNDBUF).start()
            report.check(c.hello.wait(timeout=5), 'C 连接成功')
            report.check(c.wait_until(lambda s: len(s.rows) >= 6, timeout=6), 'C 读到至少 6 条')
            c.close()
            c_seqs = c.seq_list()
            report.check(bool(c_seqs) and c_seqs[0] == 5 and c_seqs == list(range(5, c_seqs[-1] + 1)),
                         'C 断开前收到的是从 after=4 起的连续前缀', f'seq 5..{c_seqs[-1] if c_seqs else None}')
            drop_cursor = c_seqs[-1]
            c2 = StreamSubscriber(base, RUN, after=drop_cursor, label='drop-c-resume',
                                   read_delay=0).start()
            report.check(c2.wait_until(lambda s: bool(s.seq_list()) and s.seq_list()[-1] == FINAL_TOTAL,
                                       timeout=8), 'C 重连后补齐到最后一条事件')
            c2_seqs = c2.seq_list()
            report.check(c2_seqs == list(range(drop_cursor + 1, FINAL_TOTAL + 1)),
                         'C 用自己最后处理的游标从持久记录补齐，无重复',
                         f'after={drop_cursor}，收到 {c2_seqs[0] if c2_seqs else None}..{c2_seqs[-1] if c2_seqs else None}')
            c2.close()
            a.close()
            b.close()

            # ---- 阶段 9：同一 SQLite 库重启进程，按游标补齐（持久记录实证） ---
            log('\n[阶段 9] 重启服务进程，复用同一 SQLite 数据库，订阅 after=12')
            stop_server(server, worker)
            server_stopped = True
            server2, worker2, client2 = start_server(database, capacity=64, sndbuf=None)
            base2 = f'http://127.0.0.1:{server2.server_port}'
            try:
                d = StreamSubscriber(base2, RUN, after=12, label='restart-resume', read_delay=0).start()
                report.check(d.hello.wait(timeout=5), '重启后订阅连接成功')
                report.check(d.wait_until(lambda s: bool(s.seq_list()) and s.seq_list()[-1] == FINAL_TOTAL,
                                          timeout=8), f'重启后从持久记录补齐到 seq={FINAL_TOTAL}')
                d_seqs = d.seq_list()
                report.check(d_seqs == list(range(13, FINAL_TOTAL + 1)),
                             f'重启后 after=12 精确收到 13..{FINAL_TOTAL}（含两个终止边界）',
                             f'{len(d_seqs)} 条')
                tokens_d, terminal_d = d.per_request()
                expected_alpha_tail = [item for item in truth_tokens['alpha'] if item[0] > 12]
                report.check(tokens_d.get('alpha') == expected_alpha_tail,
                             '重启补齐的 alpha 词元与持久记录后缀逐条一致',
                             f"{len(tokens_d.get('alpha', []))}/{len(expected_alpha_tail)} 个")
                report.check(terminal_d.get('beta', {}).get('reason') == 'operator' and
                             terminal_d.get('alpha', {}).get('reason') == 'limit',
                             '重启补齐的终止原因保持不同：beta=cancelled/operator，alpha=completed/limit')
                d.close()
                runs = client2.ask('/api/runs')
                report.check(any(r['id'] == RUN for r in runs['runs']), '重启后运行记录仍在 SQLite 中')
            finally:
                stop_server(server2, worker2)

        finally:
            if not server_stopped:
                stop_server(server, worker)

        log('\n' + report.summary())
        if not all(ok for ok, _, _ in report.checks):
            raise ScenarioFailure('存在未通过的订阅场景校验')
        return report.summary()


def main(argv=None):
    parser = argparse.ArgumentParser(description='弦栈事件订阅复现场景')
    parser.add_argument('--quiet', action='store_true', help='只输出校验结论')
    args = parser.parse_args(argv)
    try:
        summary = run_scenario(verbose=not args.quiet)
    except ScenarioFailure as exc:
        print(f'\n场景失败：{exc}', flush=True)
        raise SystemExit(1) from exc
    print(f'\n场景完成：{summary}', flush=True)


if __name__ == '__main__':
    main()
