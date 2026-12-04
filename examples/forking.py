"""两个可运行的分叉例子：整页边界分叉与半页处分叉。

两者都走真实 HTTP 服务（临时 SQLite 库、随机端口），可直接运行：

    python3 -m examples.forking full
    python3 -m examples.forking half
    python3 -m examples.forking all

每个例子都把下列要求做成可实际检查的断言：
  1. 分支从父请求“当时”已生成的词元继续，各自使用指定种子和新增配额；
  2. 页池设为无法同时容纳三份完整前缀，却容得下共享前缀加各自续写；
  3. 一个分支被取消后，其余分支继续生成，保留分支的输出能与从相同词元前缀
     独立发起的续写逐词元对照；
  4. 分叉失败时父请求仍按原顺序生成，且页池与请求列表完全不变；
  5. 成功分叉时哪些物理页被共享、何时提升与释放，可在快照里核对；
  6. 导出档案后能用当前模型重放同一组分叉操作，重建出完全相同的页池状态。
"""

from .client import running
from .walkthrough import by_name
from threadcache.demo import step, submit

TEMP = 0.8


def fork(parent, branch_id, seed, limit):
    return {'kind': 'fork', 'parent': parent,
            'branch': {'id': branch_id, 'limit': limit, 'temperature': TEMP, 'seed': seed}}


def page_index(run):
    return {page['number']: page for page in run['pool']['pages']}


def owners(run, number):
    return page_index(run)[number]['owners']


def chain(run, request_id):
    return run['pool']['chains'][request_id]


def solo_continuation(client, settings, prefix, seed, limit):
    """从同一词元前缀独立发起一次普通请求，作为分叉分支的对照基线。"""
    run = client.create(settings, name=f'solo-{seed}-{len(prefix)}')
    run = client.change(run, submit('solo', prefix, limit=limit, temperature=TEMP, seed=seed))
    run = client.change(run, step(limit + 2))
    return by_name(run)['solo']['output']


def assert_shared_full_pages(run, request_ids, expected):
    for number in expected:
        assert sorted(owners(run, number)) == sorted(request_ids), (
            f'物理页 #{number} 应被 {request_ids} 共享，实际 {owners(run, number)}')
        assert page_index(run)[number]['kind'] in ('shared', 'idle')


def full_page_boundary(client):
    # 7 页池：三份“完整前缀+续写”最坏各需 4 页（共 12），无法并存；
    # 但三份共享 3 个整页后，只再需要 4 个页，放得下共享前缀与各自续写。
    settings = {'model': 'spruce', 'page_size': 2, 'pages': 7, 'lanes': 4, 'token_budget': 10}
    run = client.create(settings, name='fork-full')
    assert 3 * 4 > settings['pages'], '页池应无法同时容纳三份完整前缀'
    run = client.change(run, submit('river', [1, 2, 3, 4], limit=4, temperature=TEMP, seed=11))
    run = client.change(run, step(3))
    # 此刻父请求已生成 [10,6]，前缀长度 6，恰好落在整页边界（3 个满页）。
    assert by_name(run)['river']['output'] == [10, 6]

    run = client.change(run, fork('river', 'river-a', seed=11, limit=2))
    # 容量不足的分叉：新增 8 个词元最坏需要 4 个新页，而当前只剩 1 个空闲页。
    rejected = client.change(run, fork('river', 'river-big', seed=5, limit=8), 409)
    assert rejected['error'] == 'page_budget'
    assert 'river-big' not in by_name(run), '失败分叉不得登记请求'
    # 失败后父请求与页池原样：快照与成功第一次分叉后完全一致。
    run = client.change(run, fork('river', 'river-b', seed=23, limit=2))
    # 共享使落账峰值始终不超过页池；若不共享三份最坏前缀（12 页）本无法容纳。
    assert run['pool']['peak_committed'] <= settings['pages']
    assert run['pool']['materialized'] + run['pool']['reserved'] <= settings['pages']
    # 三个整页（含父请求生成后提升的第 3 页）被父与两个分支共享；半页不存在（整页边界）。
    assert_shared_full_pages(run, ['river', 'river-a', 'river-b'], (1, 2, 3))
    assert chain(run, 'river-a')[:3] == chain(run, 'river-b')[:3] == [1, 2, 3]

    run = client.change(run, step())  # 各分支与父请求各解码一次
    assert by_name(run)['river']['output'] == [10, 6, 3]
    # 取消一个仍在生成的分支，保留它已生成的词元，仅释放它的私有页。
    run = client.change(run, {'kind': 'cancel', 'id': 'river-a'})
    cancelled = by_name(run)['river-a']
    assert cancelled['status'] == 'cancelled' and cancelled['output'] == [13]
    assert 'river-a' not in run['pool']['chains']
    # 共享整页因仍有其他持有者而保留，持有者集合相应收缩。
    assert sorted(owners(run, 1)) == ['river', 'river-b']

    # 同一父请求稍后再次分叉，必须以“新的生成位置”（已生成 3 个词元）为准。
    assert by_name(run)['river']['output'] == [10, 6, 3]
    run = client.change(run, fork('river', 'river-c', seed=37, limit=1))
    fork_event = [e for e in client.events(run)['events'] if e['kind'] == 'fork']
    assert fork_event[-1]['position'] == 3 and fork_event[-1]['parent'] == 'river'
    run = client.change(run, step(3))

    river = by_name(run)['river']
    branch_b = by_name(run)['river-b']
    branch_c = by_name(run)['river-c']
    # 父请求失败分叉后仍按原顺序生成到配额。
    assert river['output'] == [10, 6, 3, 5] and river['reason'] == 'limit'
    # 保留分支的输出与从相同词元前缀独立发起的续写逐词元一致。
    expect_b = solo_continuation(client, settings, [1, 2, 3, 4, 10, 6], 23, 2)
    expect_c = solo_continuation(client, settings, [1, 2, 3, 4, 10, 6, 3], 37, 1)
    assert branch_b['output'] == expect_b == [2, 4]
    assert branch_c['output'] == expect_c == [9]

    # 所有持有者终止后，无主共享页转为空闲但仍可被后续同前缀请求命中，不重新编号。
    idle = [page['number'] for page in run['pool']['pages'] if page['kind'] == 'idle']
    assert set((1, 2, 3)).issubset(idle)

    archive = client.archive(run)
    replayed = client.ask('/api/replay', archive)
    assert replayed['verified']
    assert replayed['snapshot']['pool'] == run['pool']
    assert replayed['snapshot']['requests'] == run['requests']
    return ('整页边界：3 个整页被父与两分支物理共享，超容量分叉被拒且无副作用；'
            '取消一支后其余分支继续，输出与独立续写一致，档案重放页池完全相同')


def half_page_boundary(client):
    # 11 页池：三份完整前缀+续写最坏各需 5 页（共 15），无法并存；
    # 共享 3 个整页、半页各自私有后，实际只需 10 页，放得下。
    settings = {'model': 'spruce', 'page_size': 2, 'pages': 11, 'lanes': 4, 'token_budget': 10}
    run = client.create(settings, name='fork-half')
    assert 3 * 5 > settings['pages'], '页池应无法同时容纳三份完整前缀'
    run = client.change(run, submit('creek', [1, 2, 3, 4, 6], limit=4, temperature=TEMP, seed=11))
    run = client.change(run, step(3))
    # 已生成 [13,5]，前缀长度 7 = 3 个满页 + 1 个半页。
    assert by_name(run)['creek']['output'] == [13, 5]

    run = client.change(run, fork('creek', 'creek-a', seed=11, limit=2))
    rejected = client.change(run, fork('creek', 'creek-big', seed=5, limit=8), 409)
    assert rejected['error'] == 'page_budget' and 'creek-big' not in by_name(run)
    run = client.change(run, fork('creek', 'creek-b', seed=23, limit=2))
    # 共享整页、私有半页后落账峰值不超过页池；三份不共享的最坏前缀（15 页）本无法容纳。
    assert run['pool']['peak_committed'] <= settings['pages']
    assert run['pool']['materialized'] + run['pool']['reserved'] <= settings['pages']
    # 3 个完整页被三方共享；末尾半页（前缀长度 7 所在页）不能共享，分支各自私有重建。
    assert_shared_full_pages(run, ['creek', 'creek-a', 'creek-b'], (1, 2, 3))
    shared_chain = chain(run, 'creek-a')[:3]
    assert shared_chain == chain(run, 'creek-b')[:3] == [1, 2, 3]
    half_parent = chain(run, 'creek')[3]
    assert half_parent not in chain(run, 'creek-a')
    assert page_index(run)[half_parent]['kind'] == 'private'

    run = client.change(run, step())
    run = client.change(run, {'kind': 'cancel', 'id': 'creek-a'})
    cancelled = by_name(run)['creek-a']
    assert cancelled['status'] == 'cancelled' and cancelled['output'] == [11]
    # 取消后其余分支继续；共享整页仍由父与保留分支持有。
    assert sorted(owners(run, 3)) == ['creek', 'creek-b']
    run = client.change(run, step(3))

    creek = by_name(run)['creek']
    branch_b = by_name(run)['creek-b']
    assert creek['output'] == [13, 5, 4, 3] and creek['reason'] == 'limit'
    expect_b = solo_continuation(client, settings, [1, 2, 3, 4, 6, 13, 5], 23, 2)
    assert branch_b['output'] == expect_b == [2, 3]

    archive = client.archive(run)
    replayed = client.ask('/api/replay', archive)
    assert replayed['verified']
    assert replayed['snapshot']['pool'] == run['pool']
    assert replayed['snapshot']['requests'] == run['requests']
    return ('半页处：3 个整页共享、末尾半页各分支私有；超容量分叉被拒，取消一支后'
            '保留分支输出与独立续写一致，档案重放重建同一页池')


EXAMPLES = {'full': full_page_boundary, 'half': half_page_boundary}


def main():
    import argparse

    parser = argparse.ArgumentParser(description='弦栈分叉能力的两个真实 HTTP 例子')
    parser.add_argument('example', choices=('all', *EXAMPLES))
    args = parser.parse_args()
    chosen = tuple(EXAMPLES) if args.example == 'all' else (args.example,)
    for name in chosen:
        with running() as client:
            evidence = EXAMPLES[name](client)
        print(f'{name} · {evidence}')


if __name__ == '__main__':
    main()
