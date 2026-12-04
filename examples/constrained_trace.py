"""r003 · 结构约束生成的可复跑轨迹。

一条命令跑完真实 HTTP 工作台（临时 SQLite 库 + 随机空闲端口）：

    python3 -m examples.constrained_trace

可选：

    python3 -m examples.constrained_trace --out /tmp/r003/trace.json

轨迹内容：

1. 同一提示前缀 [1,2,3,4]（林桥钟灯）下提交多个请求，各自携带不同结构约束，
   前缀整页被复用，但每请求的允许集合与抽样轨迹互不相同；
2. ``cs-trap``：第一步字符 ``钟`` 局部合法（是字段候选 ``钟林`` 的首字），
   却会让最短完整结构长 5、超过配额 4，被配额前瞻剪枝；字符 ``林`` 沿
   ``林｜桥。`` 恰好 4 词元按时完成；
3. ``cs-end`` / ``cs-go``：同一前缀走到 ``林｜桥。`` 时，“允许结束（EOS=0）”
   与“允许继续（｜=15 → 林｜桥。｜钟。）”同时成立；用固定种子 0 / 2
   （温度 0.7、抽彩位 4）分别复现两条分支；
4. 三类结局可区分：提交期 422 ``constraint_infeasible``（完全无解，游标不动）、
   正常完成且读回下游字段标记（有可行结果）、运行中人工撤销（用户主动取消，
   保留已生成输出）；
5. ``cs-plain`` 是无约束同行请求，参数与基线走查 ``decode`` 的 eos-path 完全一致
   （[1,2,3,4], limit=4, T=0.9, seed=5），并与同进程内基线走查产生的
   eos-path 逐事件比对词元与概率，确认原约定不变。
"""

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ''):  # 允许直接 python3 examples/constrained_trace.py
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from examples.client import running
from examples.walkthrough import decode_run

PROMPT = [1, 2, 3, 4]
# 页池按“提示+配额”最坏上下文预留：五个请求的最坏提交约 10 页，故给 16 页。
SETTINGS = {'model': 'spruce', 'page_size': 4, 'pages': 16, 'lanes': 6, 'token_budget': 16}

# 配额陷阱：{head} 可取单字“林”(1 词元) 或“钟林”(2 词元)。
TRAP_CONSTRAINT = {
    'structures': [
        {'pattern': '{head}｜桥。', 'fields': {'head': ['林', '钟林']}},
    ],
}
# 同一前缀下“短结构本身完整”与“长结构续写”并存。
FORK_CONSTRAINT = {
    'structures': ['林｜桥。', '林｜桥。｜钟。'],
}
# 取消用：多字段、候选值长度不一的结构，足够在第一步后保持活动。
CANCEL_CONSTRAINT = {
    'structures': [
        {'pattern': '{a}｜{b}。｜{c}。',
         'fields': {'a': ['林', '钟林'], 'b': ['桥', '石桥'], 'c': ['钟', '云钟']}},
    ],
}
INFEASIBLE_CONSTRAINT = {'structures': ['林｜桥。｜钟。']}  # 最短 7 > limit 3

# 由 threadcache.sampler.choose 在决策抽彩位 draws=4 上预先核定的种子。
END_SEED = 0   # T=0.7, allow=(0,15) -> EOS(0)
GO_SEED = 2    # T=0.7, allow=(0,15) -> ｜(15)
END_TEMPERATURE = 0.7

PIECE = {0: '∅', 1: '林', 2: '桥', 3: '钟', 4: '灯', 5: '云', 6: '岸', 7: '潮',
         8: '舟', 9: '石', 10: '雨', 11: '纸', 12: '弦', 13: '声', 14: '。', 15: '｜'}


def submit(name, *, limit, patience=16, temperature=0.0, seed=0, constraint=None):
    request = {'id': name, 'prompt': list(PROMPT), 'limit': limit,
               'patience': patience, 'temperature': temperature, 'seed': seed}
    if constraint is not None:
        request['constraint'] = constraint
    return {'kind': 'submit', 'request': request}


def advance(steps):
    return {'kind': 'advance', 'steps': steps}


def by_id(run):
    return {request['id']: request for request in run['requests']}


def decode_events(events, request_id):
    return [event for event in events if event['kind'] == 'decode'
            and event.get('request') == request_id]


def event_line(event):
    constraint = event.get('constraint')
    line = f"    tick{event['tick']} #{event['draw']} 选 {event['token']:>2} {PIECE[event['token']]} " \
           f"p={event['probability']:.12f}"
    if constraint:
        allowed = ''.join(PIECE[t] for t in constraint['allowed']) or '—'
        local = ''.join(PIECE[t] for t in constraint['local_allowed']) or '—'
        line += f" ｜ 局部[{local}] 有效[{allowed}]"
        if constraint['quota_blocked']:
            blocked = '；'.join(
                f"{PIECE[b['token']]}({b['token']}) 最短需 {b['min_total']} > 配额 {b['limit']}"
                for b in constraint['quota_blocked'])
            line += f" ｜ 配额剪枝: {blocked}"
    return line


def run_trace(client, *, verbose=True, out_path=None):
    log = []

    def out(text=''):
        log.append(text)
        if verbose:
            print(text, flush=True)

    run = client.create(SETTINGS, name='r003-trace')
    out(f"建立运行 {run['id']}：spruce 指纹 {run['model']['signature'][:12]}，"
        f"页宽 {SETTINGS['page_size']} / 页池 {SETTINGS['pages']} / 名额 {SETTINGS['lanes']}")
    out(f"共用提示前缀 {PROMPT} = {''.join(PIECE[t] for t in PROMPT)}")

    # --- 1) 五个正常提交（各自约束不同） ---
    run = client.change(run, submit('cs-trap', limit=4, temperature=0.7, seed=12,
                                     constraint=TRAP_CONSTRAINT))
    run = client.change(run, submit('cs-end', limit=8, temperature=END_TEMPERATURE,
                                     seed=END_SEED, constraint=FORK_CONSTRAINT))
    run = client.change(run, submit('cs-go', limit=8, temperature=END_TEMPERATURE,
                                      seed=GO_SEED, constraint=FORK_CONSTRAINT))
    run = client.change(run, submit('cs-plain', limit=4, patience=8, temperature=0.9,
                                    seed=5))
    run = client.change(run, submit('cs-cancel', limit=12, temperature=0.9, seed=11,
                                   constraint=CANCEL_CONSTRAINT))
    revision_after_submits = run['revision']
    assert revision_after_submits == 5, revision_after_submits

    # --- 2) 完全无解：提交期被拒，且不消耗操作游标 ---
    rejected = client.change(run, submit('cs-nosolution', limit=3,
                                         constraint=INFEASIBLE_CONSTRAINT), expected=422)
    assert rejected['error'] == 'constraint_infeasible', rejected
    bad_char = client.change(
        run, submit('cs-bad-char', limit=8,
                    constraint={'structures': ['林山。']}), expected=422)
    assert bad_char['error'] == 'constraint_token', bad_char
    bad_field = client.change(
        run, submit('cs-bad-field', limit=8,
                    constraint={'structures': [{'pattern': '{x}。', 'fields': {'y': ['林']}}]}),
        expected=422)
    assert bad_field['error'] == 'constraint_fields', bad_field
    out(f"[无解] cs-nosolution 提交被拒 HTTP 422 {rejected['error']}：{rejected['message']}")
    out(f"[无解] 词表外字符 -> {bad_char['error']}；字段占位不一致 -> {bad_field['error']}；"
        f"失败提交后游标仍为 {revision_after_submits}")

    # --- 3) 推进两步：第 1 步接纳并预填共享整页，第 2 步各解码一次 ---
    run = client.change(run, advance(2))
    after_first = by_id(run)
    assert after_first['cs-cancel']['status'] == 'active'
    cancel_output = list(after_first['cs-cancel']['output'])
    assert cancel_output, '撤销前应至少有一个已生成词元'
    shared_page = run['pool']['chains']['cs-trap'][0]
    shared_owners = sorted(page['owners'] for page in run['pool']['pages']
                           if page['number'] == shared_page)[0]
    out(f"[前缀] 第 {run['tick']} 步：共享整页 #{shared_page} 的持有者 = {shared_owners}")
    assert shared_page in run['pool']['chains']['cs-end']
    assert shared_page in run['pool']['chains']['cs-go']
    assert shared_page in run['pool']['chains']['cs-plain']
    assert shared_owners == ['cs-cancel', 'cs-end', 'cs-go', 'cs-plain', 'cs-trap']
    for name in ('cs-end', 'cs-go', 'cs-plain', 'cs-cancel'):
        assert after_first[name]['reused'] == 4 and after_first[name]['prefill'] == 0, name
    assert after_first['cs-trap']['reused'] == 0 and after_first['cs-trap']['prefill'] == 4

    # --- 4) 用户主动取消 cs-cancel，保留此前输出并释放持有 ---
    run = client.change(run, {'kind': 'cancel', 'id': 'cs-cancel'})
    cancelled = by_id(run)['cs-cancel']
    assert cancelled['status'] == 'cancelled' and cancelled['reason'] == 'operator'
    assert cancelled['output'] == cancel_output
    assert 'cs-cancel' not in run['pool']['chains']
    out(f"[取消] cs-cancel 已撤销（reason=operator），保留输出 "
        f"{cancelled['output']} = {cancelled['text']}，页引用已释放")

    # --- 5) 推进 8 步，让其余请求走完各自约束 ---
    run = client.change(run, advance(8))
    final = run
    requests = by_id(final)
    events = client.events(final, after=0, limit=200)['events']

    out('\n=== 约束解码轨迹（每个请求的逐次抽彩与允许集合）===')
    trace_rows = {}
    for name in ('cs-trap', 'cs-end', 'cs-go', 'cs-plain', 'cs-cancel'):
        rows = decode_events(events, name)
        trace_rows[name] = rows
        out(f"-- {name}（约束: {'有' if requests[name].get('constraint') else '无'}）--")
        for row in rows:
            out(event_line(row))

    # --- 6) 配额陷阱断言：局部合法的钟被剪枝，林按时完成 ---
    trap_rows = trace_rows['cs-trap']
    first = trap_rows[0]
    assert first['token'] == 1, first
    info0 = first['constraint']
    assert info0['local_allowed'] == [1, 3], info0
    assert info0['allowed'] == [1], info0
    blocked = info0['quota_blocked']
    assert len(blocked) == 1 and blocked[0]['token'] == 3 and blocked[0]['min_total'] == 5, blocked
    assert requests['cs-trap']['status'] == 'completed'
    assert requests['cs-trap']['reason'] == 'limit'
    assert requests['cs-trap']['output'] == [1, 15, 2, 14]
    assert requests['cs-trap']['text'] == '林｜桥。'
    assert requests['cs-trap']['markers'] == [
        {'structure': 0, 'pattern': '{head}｜桥。', 'fields': {'head': '林'}}], \
        requests['cs-trap']['markers']
    out(f"\n[陷阱] cs-trap 首步证据：字符 钟(3) 局部合法但最短需 5 词元 > 配额 4，"
        f"被剪枝；字符 林(1) 沿 {requests['cs-trap']['text']} 于配额内完成，"
        f"下游标记读回 {requests['cs-trap']['markers'][0]['fields']}")

    # --- 7) 同一前缀覆盖“可结束 + 可继续”，两条分支都真实走完 ---
    end_rows = trace_rows['cs-end']
    go_rows = trace_rows['cs-go']
    # 掩码证据挂在“用该掩码抽出的事件”上：cs-end 在决策位抽到 EOS，
    # 因此 [0,15] 掩码记录在最后一条 EOS 事件；cs-go 在决策位抽到 ｜，
    # 对应 position=4 的那条 token=15 事件。
    end_decision = end_rows[-1]
    go_decision = next(row for row in go_rows if row['token'] == 15 and row['position'] == 4)
    assert end_decision['token'] == 0 and end_decision['position'] == 4
    assert end_decision['constraint']['terminal'] is True
    assert end_decision['constraint']['allowed'] == [0, 15], end_decision
    assert go_decision['constraint']['terminal'] is True
    assert go_decision['constraint']['allowed'] == [0, 15], go_decision
    assert [row['token'] for row in end_rows[:4]] == [1, 15, 2, 14]
    assert [row['token'] for row in go_rows[:5]] == [1, 15, 2, 14, 15]
    assert go_rows[-1]['token'] == 0 and go_rows[-1]['position'] == 7
    assert requests['cs-end']['output'] == [1, 15, 2, 14]
    assert requests['cs-end']['text'] == '林｜桥。'
    assert requests['cs-end']['reason'] == 'eos'
    assert requests['cs-end']['markers'][0]['fields'] == {}
    assert requests['cs-end']['markers'][0]['structure'] == 0
    assert requests['cs-go']['output'] == [1, 15, 2, 14, 15, 3, 14]
    assert requests['cs-go']['text'] == '林｜桥。｜钟。'
    assert requests['cs-go']['reason'] == 'eos'
    assert requests['cs-go']['markers'][0]['structure'] == 1
    out(f"[分叉] 同一决策前缀 {requests['cs-end']['text']}：有效集 [∅, ｜] 同时成立；")
    out(f"       seed={END_SEED} T={END_TEMPERATURE} 抽到结束符 -> cs-end = "
        f"{requests['cs-end']['text']}（reason=eos，下游标记 structure#0）")
    out(f"       seed={GO_SEED} T={END_TEMPERATURE} 抽到续写 ｜ -> cs-go = "
        f"{requests['cs-go']['text']}（reason=eos，下游标记 structure#1）")

    # --- 8) 三类结局汇总 ---
    outcomes = {
        'no_solution': {
            'request': 'cs-nosolution', 'stage': 'submit', 'http_status': 422,
            'error': rejected['error'], 'message': rejected['message'],
            'revision_before_after_failed_submit': revision_after_submits,
            'cursor_advanced': False,
        },
        'feasible': [
            {'request': name, 'status': requests[name]['status'], 'reason': requests[name]['reason'],
             'text': requests[name]['text'], 'output': requests[name]['output'],
             'markers': requests[name]['markers']}
            for name in ('cs-trap', 'cs-end', 'cs-go', 'cs-plain')
        ],
        'cancelled': {
            'request': 'cs-cancel', 'status': cancelled['status'], 'reason': cancelled['reason'],
            'retained_output': cancelled['output'], 'retained_text': cancelled['text'],
        },
    }
    out('\n=== 三类结局区分 ===')
    out(json.dumps(outcomes, ensure_ascii=False, indent=2))

    # --- 9) 无约束同行请求 vs 基线 walkthrough decode 的 eos-path ---
    plain_rows = trace_rows['cs-plain']
    assert [row['token'] for row in plain_rows] == [10, 11, 0]
    assert requests['cs-plain']['status'] == 'completed' and requests['cs-plain']['reason'] == 'eos'
    assert requests['cs-plain']['output'] == [10, 11] and requests['cs-plain']['markers'] == []
    baseline_evidence = decode_run(client)  # 复用既有基线走查：真实 HTTP + 同样参数
    custom = client.ask('/api/runs/custom')
    custom_events = client.events(custom, after=0, limit=200)['events']
    baseline_rows = decode_events(custom_events, 'eos-path')
    peer_trace = [(row['token'], row['probability']) for row in plain_rows]
    baseline_trace = [(row['token'], row['probability']) for row in baseline_rows]
    assert peer_trace == baseline_trace, (peer_trace, baseline_trace)
    out('\n=== 无约束同行对照 ===')
    out(f"cs-plain 轨迹: {[(PIECE[t] if t != 0 else 'EOS', p) for t, p in peer_trace]}")
    out(f"基线 eos-path 轨迹（examples.walkthrough decode）: "
        f"{[(PIECE[t] if t != 0 else 'EOS', p) for t, p in baseline_trace]}")
    out(f"逐事件词元与概率完全一致：{peer_trace == baseline_trace}")
    out(f"基线走查自检：{baseline_evidence}")

    # --- 10) 档案与重放：约束契约随确定性操作落库，新库重算结果一致 ---
    archive = client.archive(final)
    assert archive['format'] == 'threadcache/1'
    assert len(archive['commands']) == final['revision'] == 8
    assert archive['commands'][0]['request']['constraint']['structures'][0]['pattern'] \
        == '{head}｜桥。'
    with running() as blank:
        replayed = blank.ask('/api/replay', archive)
        assert replayed['verified'] and replayed['revision'] == 8
        replayed_requests = {r['id']: r for r in replayed['snapshot']['requests']}
        for name in ('cs-trap', 'cs-end', 'cs-go', 'cs-plain', 'cs-cancel'):
            assert replayed_requests[name]['text'] == requests[name]['text'], name
            assert replayed_requests[name]['status'] == requests[name]['status'], name
            assert replayed_requests[name]['markers'] == requests[name]['markers'], name
        tampered = {**archive, 'evidence': {**archive['evidence'], 'timeline': '0' * 64}}
        assert blank.ask('/api/replay', tampered, expected=422)['error'] == 'archive_checksum'
    out('[档案] 约束运行导出 threadcache/1 档案，新库独立重算状态与标记一致，篡改证据仍被拒')

    out('\nCONSTRAINED_TRACE_OK · 约束生成、配额前瞻、双分支、三分类与无约束兼容全部断言通过')

    evidence = {
        'run_id': run['id'], 'tick': final['tick'], 'revision': final['revision'],
        'settings': SETTINGS, 'prompt': PROMPT,
        'events': events, 'outcomes': outcomes,
        'peer_trace': peer_trace, 'baseline_peer_trace': baseline_trace,
        'shared_page': shared_page,
    }
    if out_path is not None:
        Path(out_path).write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                                  encoding='utf-8')
        out(f'完整轨迹已写入 {out_path}')
    return '约束轨迹通过：陷阱剪枝 1 例、分叉双分支 2 例、无解/可行/取消三分类、无约束同行与基线逐事件一致'


def main(argv=None):
    parser = argparse.ArgumentParser(description='弦栈结构约束生成可复跑轨迹')
    parser.add_argument('--out', help='把完整 JSON 轨迹写入该路径')
    args = parser.parse_args(argv)
    with running() as client:
        summary = run_trace(client, out_path=args.out)
    print(f'\nSUMMARY · {summary}')


if __name__ == '__main__':
    main()
