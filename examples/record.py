"""Reproducible step record for mixed decoding and multi-step prefill.

Run with ``python3 -m examples.record``.  It replays the same operation journal
as ``POST /api/demo {"mode":"mixed"}`` through the engine, prints every step's
decode / actual-prefill / page accounting, then rebuilds from a truncated journal
(the same path a service restart takes) and compares final tokens with direct
single-request inference.
"""

from threadcache.demo import MIXED_SETTINGS, step, submit
from threadcache.reconstruction import reconstruct

CANCEL = {'kind': 'cancel', 'id': 'half-cancel'}
# (id, prompt, limit, patience, temperature, seed) -- mirrors demo.mixed_scenario.
REQUESTS = (
    ('decode-host', [1, 2, 3, 4], 4, 30, 0.70, 12),
    ('cold-head', [5, 6, 7, 8, 9, 10, 11, 12, 13], 3, 30, 0, 0),
    ('short-reuse', [1, 2, 3, 4, 5, 6], 2, 20, 0, 0),
    ('deadline-tail', [14, 15], 2, 3, 0, 0),
    ('half-cancel', [9, 10, 11, 12, 13, 14, 15], 2, 30, 0, 0),
)
SOLO_SETTINGS = {**MIXED_SETTINGS, 'token_budget': 48, 'lanes': 1}


def command_log():
    return [submit(name, prompt, limit=limit, patience=patience,
                   temperature=temperature, seed=seed)
            for name, prompt, limit, patience, temperature, seed in REQUESTS]


def direct(prompt, limit, temperature=0, seed=0):
    engine, _ = reconstruct(SOLO_SETTINGS, [submit('solo', prompt, limit=limit, patience=30,
                                                   temperature=temperature, seed=seed)])
    for _ in range(10):
        engine.apply(step())
    return engine.sequences['solo'].output[:]


def print_requests(engine):
    print('请求          状态       提交 截止 准入 填完 终止  进度  预填 复用  输出')
    for sequence in engine.sequences.values():
        request = sequence.public()
        def cell(value):
            return f"{'-' if value is None else value:>3}"
        print(f"{request['id']:<12}  {request['status']:<9} {request['submitted']:>3} "
              f"{request['deadline']:>3} {cell(request['admitted'])} {cell(request['ready'])} "
              f"{cell(request['ended'])} {request['prompt_progress']:>3}/{len(request['prompt']):<3} "
              f"{request['prefill']:>3} {request['reused']:>3}  "
              f"{' '.join(map(str, request['output'])) or '—'}")


def step_record(engine, steps):
    """Advance one step at a time, keeping the live set as it was before each step."""
    rows = []
    for _ in range(steps):
        live = [f"{seq.request.id}:{seq.status}" for seq in engine.sequences.values()
                if seq.status in ('active', 'prefilling')]
        engine.apply(step())
        rows.append((engine.timeline.rows[-1], live))
    return rows


def print_steps(rows):
    print('步  解码  预填  准入  剩余  落位+保留  步前活动/预填中')
    for event, live in rows:
        print(f"{event['tick']:>2} {event['decoded']:>5} {event['prefill']:>5} "
              f"{event['admitted']:>6} {event['remaining']:>6} "
              f"{event['materialized']:>5}+{event['reserved']:<3}  " + ', '.join(live))


def print_lifecycle(engine):
    for event in engine.timeline.rows:
        if event['kind'] in ('expired', 'cancelled', 'completed'):
            print(f"第 {event['tick']} 步 {event['request']} {event['kind']} "
                  f"原因 {event['reason']} · 释放页 {event['freed'] or '—'} · "
                  f"归还保留 {event['returned']} · 进度 {event['prompt_progress']}")


def main():
    print(f"配置：{MIXED_SETTINGS}")
    print("操作序列：五条提交；推进六步；撤销 half-cancel；再推进四步\n")

    engine, _ = reconstruct(MIXED_SETTINGS, command_log())
    rows = step_record(engine, 6)
    engine.apply(CANCEL)
    rows += step_record(engine, 4)

    print_requests(engine)
    print()
    print_steps(rows)
    print()
    print_lifecycle(engine)
    pool = engine.pool.public()
    print(f"\n页池：容量 {pool['capacity']} · 峰值 {pool['peak_committed']} · "
          f"收尾落位 {pool['materialized']} · 收尾保留 {pool['reserved']}")
    for page in pool['pages']:
        print(f"  #{page['number']} {page['kind']:<6} 持有 {page['owners'] or '—'} "
              f"词元 {page['tokens']}")

    print("\n重启：在第二段预填中途截断操作，重开原库后补完")
    journal = command_log() + [step(2)]
    first, _ = reconstruct(MIXED_SETTINGS, journal)
    head = first.sequences['cold-head']
    print(f"  截断时钟 {first.tick} · cold-head {head.status} 进度 "
          f"{head.prefilled}/{len(head.request.prompt)} · 保留 {first.pool.public()['reserved']}")
    resumed, _ = reconstruct(MIXED_SETTINGS, journal + [step(8)])
    head = resumed.sequences['cold-head']
    print(f"  续跑时钟 {resumed.tick} · cold-head {head.status} 输出 "
          f"{' '.join(map(str, head.output))}")

    print("\n与单请求直接推理对照（同一温度与种子，单名额、整段预算）：")
    expected = {'decode-host': direct([1, 2, 3, 4], 4, temperature=0.70, seed=12),
                'cold-head': direct([5, 6, 7, 8, 9, 10, 11, 12, 13], 3),
                'short-reuse': direct([1, 2, 3, 4, 5, 6], 2)}
    for name, tokens in expected.items():
        mixed_tokens = engine.sequences[name].output[:]
        resumed_tokens = resumed.sequences[name].output[:]
        print(f"  {name:<12} 直接 {' '.join(map(str, tokens)):<14} "
              f"混跑 {' '.join(map(str, mixed_tokens)):<14} "
              f"重启续跑 {' '.join(map(str, resumed_tokens)):<14} "
              f"一致 {mixed_tokens == tokens and resumed_tokens == tokens}")
    cancelled = engine.sequences['half-cancel']
    print(f"  {'half-cancel':<12} 直接倒计时不同：混跑在第 {cancelled.ended} 步以 "
          f"{cancelled.reason} 终止于进度 {cancelled.prefilled}，无可见输出；"
          f"单请求完整推理为 {' '.join(map(str, direct([9, 10, 11, 12, 13, 14, 15], 2))) or '—'}")


if __name__ == '__main__':
    main()
