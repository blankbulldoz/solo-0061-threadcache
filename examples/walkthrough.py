import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from threadcache.codec import digest
from threadcache.demo import SETTINGS, step, submit

from .client import running


def by_name(run):
    return {request['id']: request for request in run['requests']}


def open_run(client):
    catalog = client.ask('/api/catalog')
    run = client.create({**SETTINGS, 'model': 'cedar'})
    assert run['model'] == catalog['models'][1] and run['revision'] == 0
    assert catalog['tokens'][0]['eos'] and run['tick'] == 0
    assert client.create({**SETTINGS, 'model': 'missing'}, 'invalid', 422)['error'] == 'model'
    assert client.ask('/api/runs')['runs'] == [{'id': 'custom', 'model': 'cedar', 'revision': 0}]
    return f"黄杉权重指纹 {run['model']['signature'][:12]}，拒绝未知权重"


def submit_run(client):
    initial = client.create(SETTINGS)
    accepted = client.change(initial, submit('small', [1, 2], limit=2))
    assert by_name(accepted)['small']['status'] == 'queued'
    assert client.change(accepted, submit('small', [2]), 409)['error'] == 'duplicate_request'
    assert client.change(accepted, submit('large', [1, 2, 3, 4], limit=7), 422)['error'] == 'context_capacity'
    assert client.change(initial, step(), 409)['error'] == 'stale_revision'
    assert client.ask('/api/runs/custom') == accepted
    return '请求入队，重复编号、上下文超限和过期写游标均未更改记录'


def prefill(client):
    initial = client.demo()
    run = client.change(initial, step())
    requests = by_name(run)
    assert (requests['river-a']['prefill'], requests['river-b']['reused']) == (4, 4)
    assert run['pool']['chains']['river-a'] == run['pool']['chains']['river-b']
    assert all(page['owners'] == ['river-a', 'river-b'] for page in run['pool']['pages'])
    assert 'short-wait' not in run['pool']['chains']
    other = client.create({**SETTINGS, 'pages': 8, 'token_budget': 10})
    other = client.change(other, submit('early', [1, 2, 3, 4]))
    other = client.change(other, submit('late', [6, 2, 3, 4]))
    other = client.change(other, step())
    assert by_name(other)['late']['reused'] == 0
    return '相同因果前缀共享两页，只有页内尾部相同的两请求不共享'


def decode_run(client):
    run = client.create(SETTINGS)
    run = client.change(run, submit('eos-path', [1, 2, 3, 4], temperature=.9, seed=5))
    run = client.change(run, submit('limit-path', [1, 2, 3, 4], limit=1))
    run = client.change(run, step(5))
    requests = by_name(run)
    assert requests['eos-path']['reason'] == 'eos' and requests['eos-path']['output'] == [10, 11]
    assert requests['limit-path']['reason'] == 'limit' and requests['limit-path']['output'] == [7]
    last = [event for event in client.events(run)['events'] if event['kind'] == 'decode' and event['request'] == 'eos-path'][-1]
    assert last['token'] == 0 and last['piece'] == '' and run['pool']['reserved'] == 0
    return '有种子解码产生雨、纸与结束符，配额路径保留最后的可见词元'


def cancel(client):
    run = client.change(client.demo(), step(2))
    before = by_name(run)['river-a']['output']
    run = client.change(run, {'kind': 'cancel', 'id': 'river-a'})
    assert before and by_name(run)['river-a']['output'] == before
    assert all(page['owners'] == ['river-b'] for page in run['pool']['pages'])
    assert list(run['pool']['chains']) == ['river-b']
    assert client.change(run, {'kind': 'cancel', 'id': 'river-a'}, 409)['error'] == 'terminal'
    return '撤销保留已提交词元、释放私有页，另一请求仍持有整页'


def expire(client):
    run = client.create({**SETTINGS, 'pages': 4, 'lanes': 3})
    run = client.change(run, submit('resident', [1, 2], limit=4))
    run = client.change(run, submit('cold-head', [3, 4], limit=4, patience=2))
    run = client.change(run, submit('warm-tail', [1, 2], limit=1))
    run = client.change(run, step())
    assert by_name(run)['warm-tail']['status'] == 'queued'
    assert any(event.get('reason') == 'page_budget' for event in client.events(run)['events'])
    run = client.change(run, step())
    assert by_name(run)['cold-head']['status'] == 'expired'
    assert by_name(run)['warm-tail']['admitted'] == 2
    return '页不足时队首阻止越队，到期先于同一步接纳'


def evict(client):
    run = client.demo(mode='played')
    events = client.events(run)['events']
    removed = [event for event in events if event['kind'] == 'evict']
    opened = [event['chain'] for event in events if event['kind'] == 'prefill' and event['request'] == 'river-a'][0]
    assert removed[0]['pages'] == [opened[0]]
    assert removed[0]['tick'] == 4 and removed[0]['request'] == 'stone-cold'
    assert all(page['number'] not in removed[0]['pages'] for page in run['pool']['pages'])
    assert run['pool']['peak_committed'] == 5
    return '冷提示触发按最近使用步和页号回收，峰值不超过五页'


def events(client):
    run = client.demo(mode='played')
    head = client.events(run, limit=5)
    tail = client.events(run, after=head['next'])
    assert head['more'] and not tail['more'] and tail['next'] == run['event_count']
    assert [e['seq'] for e in head['events'] + tail['events']] == list(range(1, tail['next'] + 1))
    assert client.ask('/api/runs/trace/events?after=999', expected=422)['error'] == 'integer'
    return f'两个读取窗口无重叠拼接 {tail["total"]} 条事件'


def export(client):
    run = client.demo(mode='played')
    archive = client.archive(run)
    data = {key: value for key, value in run.items() if key not in ('id', 'revision')}
    assert archive['evidence']['snapshot'] == digest(data)
    assert archive['evidence']['timeline'] == digest(client.events(run)['events'])
    assert len(archive['commands']) == run['revision']
    assert client.ask('/api/runs/missing/archive', expected=404)['error'] == 'run_missing'
    return f"导出档案校验 {archive['checksum'][:12]}，读档未推进运行"


def replay(client):
    run = client.demo(mode='played')
    archive = client.archive(run)
    with running() as blank:
        result = blank.ask('/api/replay', archive)
        assert result['verified'] and result['snapshot']['pool'] == run['pool']
        assert blank.ask('/api/runs')['runs'] == []
        changed = {**archive, 'evidence': {**archive['evidence'], 'timeline': '0' * 64}}
        assert blank.ask('/api/replay', changed, 422)['error'] == 'archive_checksum'
        changed['checksum'] = digest({key: value for key, value in changed.items() if key != 'checksum'})
        assert blank.ask('/api/replay', changed, 422)['error'] == 'archive_evidence'
    with TemporaryDirectory(prefix='threadcache-reopen-') as path:
        database = Path(path) / 'restart.sqlite3'
        with running(database) as first:
            historical = first.demo(mode='played')
        with running(database) as second:
            assert second.archive(historical) == archive
    return '新库独立重算，重新打开原库摘要一致，重封伪造摘要仍拒绝'


def workbench(client):
    index = client.ask('/')
    assert '<html lang="zh-CN">' in index and '前缀页池' in index
    assert "'/api/demo'" in client.ask('/main.js')
    assert '.page-meter' in client.ask('/layout.css')
    assert client.ask('/no-page', expected=404)['error'] == 'route'
    return 'HTML、样式、脚本和本地 JSON 工作台入口可访问'


PLAIN_SPEC_SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 12, 'lanes': 1, 'token_budget': 6}


def speculative_settings(draft):
    return {**PLAIN_SPEC_SETTINGS, 'speculation': {'draft': draft, 'length': 4}}


def decode_stream(events, request):
    """Per-token output that must be identical across run modes; ticks may differ."""
    keys = ('request', 'draw', 'position', 'token', 'piece', 'probability')
    return [{key: event[key] for key in keys} for event in events
            if event['kind'] == 'decode' and event['request'] == request]


def speculation_rounds(events, request):
    return [event for event in events if event['kind'] == 'speculation' and event['request'] == request]


def expected_target_positions(events, request, reason):
    """Positions the target must evaluate: every drafted candidate plus one cell
    per committed correction or bonus token. Accepted positions are committed
    from the verification pass, so they add nothing beyond the drafted count."""
    decodes = [event for event in events if event['kind'] == 'decode' and event['request'] == request]
    last_draw = decodes[-1]['draw']
    total = 0
    for event in speculation_rounds(events, request):
        total += len(event['drafted'])
        emitted = [decode for decode in decodes if decode['tick'] == event['tick']]
        for decode in emitted[event['matched']:]:
            if decode['token'] and not (decode['draw'] == last_draw and reason == 'limit'):
                total += 1
    return total


def chain_tokens(run, request):
    pages = {page['number']: page['tokens'] for page in run['pool']['pages']}
    return [token for number in run['pool']['chains'][request] for token in pages[number]]


def speculation(client):
    bad_length = speculative_settings('cedar')
    bad_length['speculation'] = {'draft': 'cedar', 'length': 0}
    assert client.create(speculative_settings('missing'), 'spec-bad', 422)['error'] == 'model'
    assert client.create(bad_length, 'spec-bad', 422)['error'] == 'integer'

    def drain(run, request):
        for _ in range(30):
            run = client.change(run, step())
            if by_name(run)[request]['status'] == 'completed':
                return run
        raise AssertionError(f'{request} 未在预期步数内完成')

    def run_request(settings, name, command):
        run = client.change(client.create(settings, name=name), command)
        return drain(run, command['request']['id'])

    def parity(plain, spec, request):
        plain_events, spec_events = client.events(plain)['events'], client.events(spec)['events']
        assert decode_stream(plain_events, request) == decode_stream(spec_events, request)
        control, candidate = by_name(plain)[request], by_name(spec)[request]
        for key in ('output', 'draws', 'reason'):
            assert control[key] == candidate[key]
        assert candidate['work']['target_positions'] == expected_target_positions(
            spec_events, request, candidate['reason'])
        return control, candidate, plain_events, spec_events

    def paired(name, command, draft='cedar'):
        request = command['request']['id']
        plain = run_request(PLAIN_SPEC_SETTINGS, f'{name}-plain', command)
        spec = run_request(speculative_settings(draft), f'{name}-spec', command)
        return (spec, *parity(plain, spec, request))

    table = []

    # 长段匹配：一轮校验连续命中四个候选，同一步推进四个位置并带出奖励词元。
    long_run, control, candidate, plain_events, spec_events = paired(
        'spec-long', submit('long', [15, 15, 13], limit=12, patience=4, temperature=2.0, seed=7))
    rounds = speculation_rounds(spec_events, 'long')
    assert len(rounds) == 1 and rounds[0]['drafted'] == [15, 13, 9, 1] and rounds[0]['matched'] == 4
    decodes = [event for event in spec_events if event['kind'] == 'decode']
    assert len(decodes) == 5 and len({event['tick'] for event in decodes}) == 1
    assert len({event['tick'] for event in plain_events if event['kind'] == 'decode'}) == 5
    assert (long_run['tick'], candidate['work']['rounds']) == (2, 1)
    assert candidate['work']['target_positions'] == control['work']['target_positions'] == 4
    table.append(('长段匹配', control, candidate))

    # 草稿上限：云杉为云杉起草时全部命中，顺序轮次约为抽样的五分之一。
    _, control, candidate, _, _ = paired(
        'spec-ceiling', submit('ceiling', [1, 2, 3, 4], limit=12, patience=4, temperature=0.7, seed=12),
        draft='spruce')
    work = candidate['work']
    assert (work['rounds'], work['checks'], work['matched'], work['bonus']) == (3, 10, 10, 2)
    assert (work['target_positions'], control['work']['target_positions']) == (12, 11)
    table.append(('草稿全中', control, candidate))

    # 频繁失配：中途检查页链，被否决的草稿没有进入云杉上下文。
    spec = client.create(speculative_settings('cedar'), name='spec-mismatch-spec')
    spec = client.change(spec, submit('mismatch', [1, 2, 3, 4], limit=10, patience=4))
    spec = client.change(spec, step(2))
    first = speculation_rounds(client.events(spec)['events'], 'mismatch')[0]
    assert first['matched'] == 0 and first['discarded'] == [5, 3, 1, 15]
    assert chain_tokens(spec, 'mismatch') == [1, 2, 3, 4] + by_name(spec)['mismatch']['output']
    spec = drain(spec, 'mismatch')
    plain = run_request(PLAIN_SPEC_SETTINGS, 'spec-mismatch-plain',
                        submit('mismatch', [1, 2, 3, 4], limit=10, patience=4))
    control, candidate, _, _ = parity(plain, spec, 'mismatch')
    work = candidate['work']
    assert (work['rounds'], work['matched'], work['checks']) == (10, 0, 10)
    assert (work['target_positions'], control['work']['target_positions']) == (43, 9)
    table.append(('频繁失配', control, candidate))

    # 候选跨过结束符：校验在失配或接受的结束符处停止，尾部一律丢弃。
    spec = client.create(speculative_settings('cedar'), name='spec-eos-spec')
    spec = client.change(spec, submit('eos-cross', [1, 2, 3, 4], limit=4, patience=4,
                                      temperature=0.9, seed=5))
    spec = client.change(spec, step(2))
    first = speculation_rounds(client.events(spec)['events'], 'eos-cross')[0]
    assert first['drafted'] == [9, 9, 0, 9] and first['matched'] == 0
    assert chain_tokens(spec, 'eos-cross') == [1, 2, 3, 4] + by_name(spec)['eos-cross']['output']
    spec = drain(spec, 'eos-cross')
    plain = run_request(PLAIN_SPEC_SETTINGS, 'spec-eos-plain',
                        submit('eos-cross', [1, 2, 3, 4], limit=4, patience=4, temperature=0.9, seed=5))
    control, candidate, _, spec_events = parity(plain, spec, 'eos-cross')
    rounds = speculation_rounds(spec_events, 'eos-cross')
    assert [(event['drafted'], event['matched'], event['discarded']) for event in rounds] == [
        ([9, 9, 0, 9], 0, [9, 9, 0, 9]), ([9, 0, 9], 0, [9, 0, 9]), ([0, 9], 1, [9])]
    finished = [event for event in spec_events if event['kind'] == 'completed'][0]
    assert finished['output'] == [10, 11] and finished['reason'] == 'eos'
    table.append(('候选跨 EOS', control, candidate))

    # 只剩一个输出名额：草稿长度随剩余配额收缩，最后一轮只提一个词元且不多抽。
    _, control, candidate, _, spec_events = paired(
        'spec-slot', submit('one-slot', [1, 1, 1], limit=5, patience=4, temperature=2.0, seed=3))
    rounds = speculation_rounds(spec_events, 'one-slot')
    assert [len(event['drafted']) for event in rounds] == [4, 4, 2, 1]
    assert (rounds[-1]['drafted'], rounds[-1]['matched']) == ([3], 1)
    assert candidate['reason'] == 'limit' and candidate['work']['bonus'] == 0
    table.append(('单名额收尾', control, candidate))

    # 投机运行的轨迹档案同样可独立重算。
    archive = client.archive(long_run)
    result = client.ask('/api/replay', archive)
    assert result['verified'] and result['revision'] == long_run['revision']
    assert result['snapshot'] == {key: value for key, value in long_run.items()
                                  if key not in ('id', 'revision')}

    print('投机解码对照 · 目标端与草稿端工作量')
    print('  场景 · 模式 · 抽样 · 顺序轮次 · 命中/检查 · 目标端位置 · 草稿端位置')
    for label, control, candidate in table:
        for request, mode in ((control, '普通'), (candidate, '投机')):
            work = request['work']
            rounds = work['rounds'] or request['draws']
            hits = f"{work['matched']}/{work['checks']}" if mode == '投机' else '—'
            print(f"  {label} · {mode} · {request['draws']} · {rounds} · {hits} · "
                  f"{work['target_positions']} · {work['draft_positions']}")
    return '逐词元、抽样次数与结束原因同普通运行一致，一轮最多推进 5 词元，被否决草稿不进云杉上下文'


WALKS = {'open': open_run, 'submit': submit_run, 'prefill': prefill, 'decode': decode_run,
         'cancel': cancel, 'expire': expire, 'evict': evict, 'events': events, 'export': export,
         'replay': replay, 'workbench': workbench, 'speculation': speculation}


def main():
    parser = argparse.ArgumentParser(description='通过真实 HTTP 客户端走查弦栈')
    parser.add_argument('workflow', choices=['all', *WALKS])
    args = parser.parse_args()
    for name in WALKS if args.workflow == 'all' else [args.workflow]:
        with running() as client:
            evidence = WALKS[name](client)
        print(f'{name} · {evidence}')


if __name__ == '__main__':
    main()
