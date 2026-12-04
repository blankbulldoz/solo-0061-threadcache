"""自定义终止串（同一起点最长匹配 + 等待消歧）的可复跑逐步观察。

复跑方式（在仓库根目录）::

    python3 -m examples.stopstrings
    python3 -m examples.walkthrough stop

脚本在临时 SQLite 库与随机空闲端口上启动真实 HTTP 服务，逐次推进并同时
读取快照与事件，覆盖五类轨迹：

- ``stop-long``      已公开一段普通文本后，最终接成长串「林桥。」；
- ``stop-fallback``  「林桥」已完整命中而长串接不上，退回短串「林桥」，
                     消歧词元「钟」只留在解码轨迹中；
- ``stop-half-eos``  只匹配到半个候选「林」就遇到 EOS，半截文本放行收尾；
- ``stop-half-limit`` 只匹配到半个候选「林」就用尽输出配额，末词保留；
- ``stop-cancel``    停在「短串已匹配、长串待接」的等待步时被撤销，
                     此前已公开的「潮」原样保留，重复撤销被拒绝。

每个场景导出轨迹档案，提交到另一个空白服务重放，并在进程内用档案命令
重算事件序列，核对可见词元、待决窗口与结束原因完全一致。模型权重由仓库
固定种子构建，因此下列词元轨迹在任何机器上复跑都相同。
"""

from threadcache.reconstruction import reconstruct
from threadcache.stops import token_patterns
from threadcache.words import PIECES

from .client import running
from .walkthrough import by_name

SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 8, 'lanes': 4, 'token_budget': 8}
STOPS = ['林桥', '林桥。']

# 每条期望轨迹都由固定权重 + 固定（提示, 温度, 种子）确定；
# decode_tokens 含 EOS（0），是逐步观察的确定性基线。
SCENARIOS = [
    {
        'id': 'stop-long', 'title': '① 最终接成长串「林桥。」（含已公开前缀）',
        'prompt': [1, 5, 15], 'temperature': 0.7, 'seed': 464, 'limit': 12,
        'stop': STOPS, 'max_steps': 12,
        'decode_tokens': [10, 11, 7, 2, 13, 11, 1, 2, 14],
        'gate_kinds': ['stop_candidate', 'stop_wait', 'stop_match'],
        'final': {'status': 'completed', 'reason': 'stop',
                  'output': [10, 11, 7, 2, 13, 11], 'held': [], 'stop_waiting': False},
        'stop_match': {'string': '林桥。', 'tokens': [1, 2, 14], 'resolution': 'long'},
    },
    {
        'id': 'stop-fallback', 'title': '② 长串接不上，退回已匹配短串「林桥」',
        'prompt': [1, 2, 3, 4], 'temperature': 0.7, 'seed': 332, 'limit': 8,
        'stop': STOPS, 'max_steps': 8,
        'decode_tokens': [7, 1, 2, 3],
        'gate_kinds': ['stop_candidate', 'stop_wait', 'stop_match'],
        'final': {'status': 'completed', 'reason': 'stop', 'output': [7],
                  'held': [], 'stop_waiting': False},
        'stop_match': {'string': '林桥', 'tokens': [1, 2],
                       'resolution': 'short_fallback', 'lookahead': 3},
    },
    {
        'id': 'stop-half-eos', 'title': '③ 半个候选「林」遇到 EOS，半截文本放行',
        'prompt': [1, 5, 15], 'temperature': 0.5, 'seed': 21, 'limit': 8,
        'stop': STOPS, 'max_steps': 6,
        'decode_tokens': [1, 0],
        'gate_kinds': ['stop_candidate', 'stop_flush'],
        'final': {'status': 'completed', 'reason': 'eos', 'output': [1],
                  'held': [], 'stop_waiting': False},
        'flush': {'cause': 'eos', 'tokens': [1]},
    },
    {
        'id': 'stop-half-limit', 'title': '④ 半个候选「林」用尽配额，末词保留',
        'prompt': [1, 5, 15], 'temperature': 0.0, 'seed': 0, 'limit': 1,
        'stop': STOPS, 'max_steps': 4,
        'decode_tokens': [1],
        'gate_kinds': ['stop_candidate', 'stop_flush'],
        'final': {'status': 'completed', 'reason': 'limit', 'output': [1],
                  'held': [], 'stop_waiting': False},
        'flush': {'cause': 'limit', 'tokens': [1]},
    },
    {
        'id': 'stop-cancel', 'title': '⑤ 等待长串期间撤销，已公开内容保留',
        'prompt': [1, 2, 3, 4], 'temperature': 0.7, 'seed': 332, 'limit': 8,
        'stop': STOPS, 'max_steps': 8, 'cancel_on_wait': True,
        'decode_tokens': [7, 1, 2],
        'gate_kinds': ['stop_candidate', 'stop_wait'],
        'final': {'status': 'cancelled', 'reason': 'operator', 'output': [7],
                  'held': [1, 2], 'stop_waiting': True},
        'cancel_event_held': [1, 2],
    },
]


class Checks:
    def __init__(self, title):
        self.title = title
        self.items = []
        self.failures = []

    def check(self, name, ok, detail=''):
        self.items.append((name, bool(ok)))
        mark = '✓' if ok else '✗'
        line = f'    {mark} {name}'
        if not ok:
            line += f' — 实际：{detail}'
            self.failures.append(f'{name}（{detail}）')
        print(line)
        return ok

    def require(self, name, actual, expected):
        ok = actual == expected
        self.check(name, ok, f'期望 {expected!r}，实际 {actual!r}')

    def raise_if_failed(self):
        if self.failures:
            raise AssertionError(f'{self.title} 有 {len(self.failures)} 项核对失败：'
                                 + '；'.join(self.failures))


def piece(token):
    return PIECES[token] or 'EOS'


RESOLUTION_LABELS = {
    'long': '接出更长串，按最长串收尾',
    'exact': '精确命中终止串',
    'short_fallback': '长串接不上，退回已匹配短串',
    'closed_eos': 'EOS 终止等待，按已匹配短串收尾',
    'closed_limit': '配额终止等待，按已匹配短串收尾',
}


def format_event(event):
    kind = event['kind']
    if kind == 'decode':
        return (f"decode #{event['draw']} {piece(event['token'])}[{event['token']}]"
                f" p={event['probability']:.4f}")
    if kind == 'stop_candidate':
        return (f"stop_candidate 扣下待决「{event['held_text']}」{event['held']}；"
                f"仍可能接出：{('、'.join(event['alive']))}")
    if kind == 'stop_wait':
        return (f"stop_wait 短串「{event['matched']}」已完整匹配 {event['matched_tokens']}，"
                f"同起点长串 {('、'.join(event['longer']))} 仍可延伸 → 多等一个词元消歧")
    if kind == 'stop_match':
        extra = ''
        if event.get('lookahead') is not None:
            extra = f"；消歧词元 {event.get('lookahead_piece') or piece(event['lookahead'])}" \
                    f"[{event['lookahead']}] 不进入可见输出"
        return (f"stop_match 命中终止串「{event['stop']}」{event['stop_tokens']}"
                f"（{RESOLUTION_LABELS.get(event['resolution'], event['resolution'])}）{extra}")
    if kind == 'stop_flush':
        return (f"stop_flush 半截候选「{event['text']}」{event['tokens']} 未能成串，"
                f"作为普通文本放行（原因 {event['cause']}）")
    if kind in ('completed', 'cancelled', 'expired'):
        text_value = ''.join(PIECES[t] for t in event.get('output', []))
        tail = f" stop={event['stop']['string'] if event.get('stop') else '—'}"
        return f"{kind} 结束 reason={event['reason']} 公开文本=「{text_value}」{tail}"
    if kind == 'prefill':
        return f"prefill 本步计算 {event['computed']} 词元，复用整页 {event['reused']} 词元"
    return None


def print_step_events(events):
    for event in events:
        rendered = format_event(event)
        if rendered:
            print(f'      · {rendered}')


def drain_events(client, run, cursor, events):
    page = client.events(run, after=cursor, limit=100)
    events.extend(page['events'])
    return page['next']


def replay_archive(blank, client, run, checks):
    archive = client.archive(run)
    replayed = blank.ask('/api/replay', archive)
    checks.check('空白服务档案重放 verified', replayed.get('verified') is True,
                 str(replayed)[:200])
    return archive, replayed


def run_scenario(client, blank, spec, verbose=True):
    sid = spec['id']
    checks = Checks(f"场景 {sid}")
    run = client.create(SETTINGS, name=sid)
    signature = run['model']['signature']
    if verbose:
        print(f"\n{'=' * 78}")
        print(f"{spec['title']}  [run={sid}]")
        print(f"  模型 {run['model']['name']} 指纹 {signature[:16]}…  "
              f"设置 page_size={SETTINGS['page_size']} pages={SETTINGS['pages']} "
              f"lanes={SETTINGS['lanes']} budget={SETTINGS['token_budget']}")
        print(f"  请求 prompt={spec['prompt']} temperature={spec['temperature']} "
              f"seed={spec['seed']} limit={spec['limit']} stop={spec['stop']}")

    request = {'id': sid, 'prompt': spec['prompt'], 'limit': spec['limit'],
               'patience': 64, 'temperature': spec['temperature'], 'seed': spec['seed'],
               'stop': spec['stop']}
    run = client.change(run, {'kind': 'submit', 'request': request})
    cursor = 0
    events = []
    cursor = drain_events(client, run, cursor, events)
    req = by_name(run)[sid]
    ledger = [(run['tick'], list(req['output']), list(req['held']))]
    if verbose:
        print(f"  提交后快照：tick={run['tick']} 状态={req['status']} "
              f"终止串配置={req['stop']}")

    wait_snapshot = None
    for advance_index in range(1, spec['max_steps'] + 1):
        run = client.change(run, {'kind': 'advance', 'steps': 1})
        before = cursor
        cursor = drain_events(client, run, cursor, events)
        new_events = events[before:]
        req = by_name(run)[sid]
        ledger.append((run['tick'], list(req['output']), list(req['held'])))
        if verbose:
            print(f"  ▶ 推进第 {advance_index} 步 → 时钟 tick={run['tick']}")
            print_step_events(new_events)
            pending = f" 待决=「{req['held_text']}」{req['held']}" if req['held'] else ''
            match = f" 命中={req['stop_match']['string']}({req['stop_match']['resolution']})" \
                if req['stop_match'] else ''
            print(f"      快照：状态={req['status']} 原因={req['reason'] or '—'} "
                  f"已公开文本=「{req['text']}」{req['output']}{pending}{match}")
        if spec.get('cancel_on_wait') and any(e['kind'] == 'stop_wait' for e in new_events):
            wait_snapshot = run
            break
        if req['status'] in ('completed', 'cancelled', 'expired'):
            break

    if spec.get('cancel_on_wait'):
        if wait_snapshot is None:
            raise AssertionError(f'{sid}: 未在预期步数内观察到 stop_wait 等待状态')
        before_cancel = by_name(run)[sid]
        published_before_cancel = list(before_cancel['output'])
        held_at_wait = list(before_cancel['held'])
        if verbose:
            print(f"  ▶ 等待期间发送 cancel（撤销 {sid}）")
        before_cancel_events = len(events)
        run = client.change(run, {'kind': 'cancel', 'id': sid})
        cursor = drain_events(client, run, cursor, events)
        req = by_name(run)[sid]
        if verbose:
            print_step_events(events[before_cancel_events:])
            print(f"      撤销后快照：状态={req['status']} 原因={req['reason']} "
                  f"已公开文本=「{req['text']}」{req['output']} 冻结待决={req['held']}")
        rejected = client.change(run, {'kind': 'cancel', 'id': sid}, expected=409)
        checks.check('重复撤销被 409 拒绝', rejected['error'] == 'terminal',
                     f"error={rejected.get('error')!r}")
        checks.require('撤销前已公开内容', req['output'], published_before_cancel)
        checks.require('等待窗口冻结在快照中', req['held'], held_at_wait)
        checks.require('撤销后状态/原因', (req['status'], req['reason']),
                       ('cancelled', 'operator'))
        checks.check('撤销后请求链已释放', sid not in run['pool']['chains']
                     and not any(sid in page['owners'] for page in run['pool']['pages']),
                     f"chains={run['pool']['chains']}")
        cancel_events = [e for e in events if e['kind'] == 'cancelled' and e.get('request') == sid]
        checks.check('撤销事件唯一', len(cancel_events) == 1, f'{len(cancel_events)} 条')
        if cancel_events:
            term = cancel_events[-1]
            checks.require('撤销事件公开输出与快照一致', term.get('output'), req['output'])
            checks.require('撤销事件冻结待决窗口', term.get('held'), spec['cancel_event_held'])
            checks.check('撤销事件不携带终止串命中', term.get('stop') is None)

    # 补齐事件页（本场景事件量很小，通常一页已读完）。
    while cursor < run['event_count']:
        cursor = drain_events(client, run, cursor, events)

    req = by_name(run)[sid]
    req_events = [e for e in events if e.get('request') == sid]
    decode_tokens = [e['token'] for e in req_events if e['kind'] == 'decode']
    gate_kinds = [e['kind'] for e in req_events if e['kind'].startswith('stop_')]
    terminal_events = [e for e in events
                       if e['kind'] in ('completed', 'cancelled', 'expired')
                       and e.get('request') == sid]
    term = terminal_events[-1] if terminal_events else None

    if verbose:
        print('  ── 事件与快照核对 ──')

    # 确定性轨迹与闸门事件序列。
    checks.require('解码词元序列（含 EOS）', decode_tokens, spec['decode_tokens'])
    checks.require('闸门事件顺序', gate_kinds, spec['gate_kinds'])

    # 快照终态。
    for key, expected in spec['final'].items():
        checks.require(f'快照 {key}', req.get(key), expected)
    checks.require('快照 text 与 output 一致', req['text'],
                   ''.join(PIECES[t] for t in req['output']))

    # 已公开内容单调追加、从不撤回：每一步的 output 都是后续快照的前缀。
    prefix_ok = all(ledger[i][1] == ledger[i + 1][1][:len(ledger[i][1])]
                    for i in range(len(ledger) - 1))
    checks.check('逐步快照的公开词元只追加不撤回', prefix_ok,
                 f'ledger={[row[1] for row in ledger]}')
    if term is not None:
        checks.require('终止事件 reason 与快照一致', term.get('reason'), req['reason'])
        checks.require('终止事件 output 与快照一致', term.get('output'), req['output'])
        checks.check('终止事件序号为最后一条请求事件',
                     terminal_events[-1]['seq'] == max(e['seq'] for e in req_events
                                                        if e['seq'] <= terminal_events[-1]['seq']),
                     '')

    # 终止串本身绝不出现在可见输出（字符串与词元子序列两层核对）。
    for stop_text, pattern in zip(spec['stop'], token_patterns(spec['stop'])):
        checks.check(f'终止串「{stop_text}」不作为文本出现', stop_text not in req['text'],
                     f"text={req['text']!r}")
        token_leak = any(tuple(req['output'][i:i + len(pattern)]) == pattern
                         for i in range(len(req['output']) - len(pattern) + 1))
        checks.check(f'终止串词元序列 {list(pattern)} 不在公开 output 中', not token_leak,
                     f'output={req["output"]}')

    # 终止事件携带的 stop 证据必须与快照 stop_match 完全一致（含 resolution）。
    checks.require('终止事件 stop 证据与快照 stop_match 一致',
                   (term or {}).get('stop'), req['stop_match'])

    if 'stop_match' in spec:
        checks.require('快照 stop_match 关键字段',
                       {key: req['stop_match'].get(key) for key in
                        ('string', 'tokens', 'resolution')
                        + (('lookahead',) if 'lookahead' in spec['stop_match'] else ())},
                       {key: spec['stop_match'][key] for key in
                        ('string', 'tokens', 'resolution')
                        + (('lookahead',) if 'lookahead' in spec['stop_match'] else ())})
        match_events = [e for e in req_events if e['kind'] == 'stop_match']
        checks.check('stop_match 事件恰有一条', len(match_events) == 1,
                     f'{len(match_events)} 条')
        if match_events:
            me = match_events[-1]
            checks.require('stop_match 事件 resolution', me.get('resolution'),
                           spec['stop_match']['resolution'])
            checks.require('stop_match 事件 stop', me.get('stop'),
                           spec['stop_match']['string'])

    if 'flush' in spec:
        flushes = [e for e in req_events if e['kind'] == 'stop_flush']
        checks.check('stop_flush 事件恰有一条', len(flushes) == 1, f'{len(flushes)} 条')
        if flushes:
            checks.require('放行原因与词元', (flushes[-1].get('cause'), flushes[-1].get('tokens')),
                           (spec['flush']['cause'], spec['flush']['tokens']))

    # 导出档案 -> 空白服务 HTTP 重放 -> 进程内命令重算事件，三重一致。
    archive, replayed = replay_archive(blank, client, run, checks)
    rep_req = by_name(replayed['snapshot'])[sid]
    for key in ('status', 'reason', 'output', 'text', 'held', 'held_text',
                'stop_waiting', 'stop_match', 'stop'):
        checks.require(f'重放快照 {key}', rep_req.get(key), req.get(key))
    engine, _ = reconstruct(archive['settings'], archive['commands'])
    checks.require('档案命令重算的事件序列与 HTTP 观察一致', engine.timeline.rows, events)
    checks.check('档案校验值存在且为 64 位摘要',
                 isinstance(archive.get('checksum'), str) and len(archive['checksum']) == 64,
                 str(archive.get('checksum')))

    if verbose:
        print(f"  档案 {archive['checksum'][:12]}… 重放可见文本=「{rep_req['text']}」 "
              f"结束原因={rep_req['reason']}"
              f"（{rep_req['stop_match']['string'] if rep_req['stop_match'] else '无终止串命中'}）")
        passed = sum(1 for _, ok in checks.items if ok)
        print(f"  核对结果：{passed}/{len(checks.items)} 项通过")
    checks.raise_if_failed()
    return {'id': sid, 'title': spec['title'], 'status': req['status'],
            'reason': req['reason'], 'visible_text': req['text'],
            'output': req['output'], 'stop_match': req['stop_match'],
            'checks': len(checks.items), 'failures': len(checks.failures),
            'checksum': archive['checksum']}


def run_all(client, *, verbose=True):
    """在调用方提供的 HTTP 客户端服务上跑完五个场景；另起空白服务做重放。"""
    with running() as blank:
        summaries = [run_scenario(client, blank, spec, verbose=verbose)
                     for spec in SCENARIOS]
    if verbose:
        print(f"\n{'=' * 78}")
        print('全部终止串观察场景通过：事件、快照、撤销保留与档案重放一致。')
        for summary in summaries:
            hit = summary['stop_match']['string'] if summary['stop_match'] else '—'
            passed = summary['checks'] - summary['failures']
            print(f"  {summary['id']:<16} {summary['status']:<9} "
                  f"reason={summary['reason']:<8} 可见=「{summary['visible_text']}」 "
                  f"终止串={hit} 核对 {passed}/{summary['checks']}")
    return summaries


def main():
    with running() as client:
        run_all(client, verbose=True)


if __name__ == '__main__':
    main()
