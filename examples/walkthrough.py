import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from threadcache.codec import digest
from threadcache.demo import MIXED_SETTINGS, SETTINGS, step, submit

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


def long_prompt(client):
    """A prompt larger than one step's budget is accepted and filled in pieces."""
    run = client.create({**SETTINGS, 'pages': 8, 'lanes': 1})
    run = client.change(run, submit('cold-head', [5, 6, 7, 8, 9, 10, 11, 12], limit=2))
    assert run['settings']['token_budget'] < 8 and by_name(run)['cold-head']['prompt_progress'] == 0
    run = client.change(run, step())
    request = by_name(run)['cold-head']
    assert request['status'] == 'prefilling' and request['prompt_progress'] == 5
    assert run['pool']['reserved'] == 2 and run['pool']['chains']['cold-head'] == [1, 2, 3]
    run = client.change(run, step(2))
    request = by_name(run)['cold-head']
    assert request['status'] == 'active' and request['ready'] == 2 and request['prefill'] == 8
    pieces = [event for event in client.events(run)['events'] if event['kind'] == 'prefill']
    assert [event['computed'] for event in pieces] == [5, 3]
    assert [event['complete'] for event in pieces] == [False, True]
    assert run['pool']['reserved'] == 0
    return '跨步预填在第二段补完后才进入生成，事件保留每步实际计算量'


MIXED_REQUESTS = (
    ('decode-host', [1, 2, 3, 4], 4, 30, 0.70, 12),
    ('cold-head', [5, 6, 7, 8, 9, 10, 11, 12, 13], 3, 30, 0, 0),
    ('short-reuse', [1, 2, 3, 4, 5, 6], 2, 20, 0, 0),
    ('deadline-tail', [14, 15], 2, 3, 0, 0),
    ('half-cancel', [9, 10, 11, 12, 13, 14, 15], 2, 30, 0, 0),
)


def opened(client, name):
    run = client.create(MIXED_SETTINGS, name)
    for request, prompt, limit, patience, temperature, seed in MIXED_REQUESTS:
        run = client.change(run, submit(request, prompt, limit=limit, patience=patience,
                                        temperature=temperature, seed=seed))
    return run


def mixed(client):
    run = opened(client, 'mixed-steps')
    requests = by_name(run)
    assert all(request['status'] == 'queued' for request in requests.values())
    run = client.change(run, step())
    requests = by_name(run)
    assert requests['decode-host']['status'] == 'active'
    assert requests['cold-head']['status'] == 'prefilling' and requests['cold-head']['prompt_progress'] == 1
    assert requests['short-reuse']['status'] == 'queued' and requests['deadline-tail']['status'] == 'queued'
    run = client.change(run, step(4))
    requests = by_name(run)
    ticks = [event for event in client.events(run)['events'] if event['kind'] == 'tick']
    assert [event['decoded'] for event in ticks[:5]] == [0, 1, 1, 2, 2]
    assert [event['prefill'] for event in ticks[:5]] == [5, 4, 4, 0, 2]
    assert requests['cold-head']['status'] == 'active' and requests['cold-head']['output'] == [11, 3]
    assert requests['short-reuse']['reused'] == 4 and requests['short-reuse']['admitted'] == 5
    assert requests['deadline-tail']['status'] == 'expired' and requests['half-cancel']['status'] == 'queued'
    run = client.change(run, step())
    request = by_name(run)['half-cancel']
    assert request['status'] == 'prefilling' and request['prompt_progress'] == 3
    done = client.change(run, {'kind': 'cancel', 'id': 'half-cancel'})
    request = by_name(done)['half-cancel']
    assert request['status'] == 'cancelled' and request['prompt_progress'] == 3 and request['output'] == []
    assert done['pool']['reserved'] == 0 and 'half-cancel' not in done['pool']['chains']
    return '解码与跨步预填混跑，暖预填复用整页，半成品撤销即归还保留页'


def restart(client):
    with TemporaryDirectory(prefix='threadcache-mixed-') as path:
        database = Path(path) / 'restart.sqlite3'
        with running(database) as first:
            run = opened(first, 'mixed')
            midway = first.change(run, step(2))
            archive = first.archive(midway)
            assert by_name(midway)['cold-head']['status'] == 'prefilling'
            assert by_name(midway)['cold-head']['prompt_progress'] == 5
            assert midway['pool']['reserved'] == 4 and midway['tick'] == 2
        with running(database) as second:
            resumed = second.change(second.ask('/api/runs/mixed'), step(8))
            assert by_name(resumed)['cold-head']['status'] == 'completed'
            assert by_name(resumed)['cold-head']['output'] == [11, 3, 2]
            assert second.archive(resumed)['evidence'] != archive['evidence']
        with running() as fresh:
            replay = fresh.ask('/api/replay', archive)
            assert replay['verified'] and replay['snapshot']['tick'] == 2
            assert replay['snapshot']['requests'] == midway['requests']
    solo = client.create({**MIXED_SETTINGS, 'token_budget': 48, 'lanes': 1}, name='cold-solo')
    solo = client.change(solo, submit('cold-head', [5, 6, 7, 8, 9, 10, 11, 12, 13], limit=3))
    solo = client.change(solo, step(8))
    assert by_name(solo)['cold-head']['output'] == [11, 3, 2]
    sampled = client.create({**MIXED_SETTINGS, 'token_budget': 48, 'lanes': 1}, name='sample-solo')
    sampled = client.change(sampled, submit('decode-host', [1, 2, 3, 4], limit=4, temperature=0.70, seed=12))
    sampled = client.change(sampled, step(8))
    mixed_run = opened(client, 'mixed-check')
    mixed_run = client.change(mixed_run, step(8))
    mixed_run = client.change(mixed_run, step(2))
    assert by_name(mixed_run)['cold-head']['output'] == [11, 3, 2]
    assert by_name(mixed_run)['decode-host']['output'] == by_name(sampled)['decode-host']['output']
    assert by_name(mixed_run)['half-cancel']['reason'] == 'limit'
    return '中间预填后重开原库继续，冷提示与种子解码均与单请求直接推理一致'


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


WALKS = {'open': open_run, 'submit': submit_run, 'prefill': prefill, 'decode': decode_run,
         'long-prompt': long_prompt, 'mixed': mixed, 'restart': restart, 'cancel': cancel,
         'expire': expire, 'evict': evict, 'events': events, 'export': export,
         'replay': replay, 'workbench': workbench}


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
