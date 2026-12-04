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
    subscribe = client.ask('/subscribe')
    assert '事件订阅页（SSE）' in subscribe and '/subscribe.js' in subscribe
    assert 'EventSource' in client.ask('/subscribe.js')
    assert client.ask('/no-page', expected=404)['error'] == 'route'
    return 'HTML、样式、脚本、订阅页和本地 JSON 工作台入口可访问'


def stream(client):
    from .stream_demo import run_scenario
    return run_scenario(verbose=False)


WALKS = {'open': open_run, 'submit': submit_run, 'prefill': prefill, 'decode': decode_run,
         'cancel': cancel, 'expire': expire, 'evict': evict, 'events': events, 'export': export,
         'replay': replay, 'workbench': workbench, 'stream': stream}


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
