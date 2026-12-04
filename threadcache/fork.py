from .faults import Problem
from .fields import decimal, identifier, integer, object_fields
from .lifecycle import TERMINAL
from .prefill import fill
from .requests import Request, Sequence
from .reservation import page_count
from .words import prompt_ids

# 分支在分叉当步直接进入活动集，不经过排队；该期限仅用于补全请求契约，永不生效。
FORWARD_PATIENCE = 8


def _branch_options(source, model):
    # patience 仅为兼容普通请求表单而允许出现，分支采用固定 FORWARD_PATIENCE。
    object_fields(source, ('id', 'limit'), ('temperature', 'seed', 'prompt', 'patience'))
    return (
        identifier(source['id'], '分支编号'),
        integer(source['limit'], 1, model.context - 1, '新增输出配额'),
        decimal(source.get('temperature', 0), 0, 2, '温度'),
        integer(source.get('seed', 0), 0, 2**32 - 1, '随机种子'),
    )


def parse_branch(raw, settings, model):
    """客户端分叉：只给编号、新增配额和种子，前缀由父请求当前生成位置补全。"""
    object_fields(raw, ('kind', 'parent', 'branch'))
    branch_id, limit, temperature, seed = _branch_options(raw['branch'], model)
    return Request(branch_id, (), limit, FORWARD_PATIENCE, temperature, seed)


def parse_fork(raw, settings, model):
    """规范化分叉：分支 request 已携带完整词元前缀，用于操作重放。"""
    object_fields(raw, ('kind', 'parent', 'request'))
    source = raw['request']
    branch_id, limit, temperature, seed = _branch_options(source, model)
    capacity = min(model.context, settings.page_size * settings.pages)
    prompt = prompt_ids(source['prompt'], capacity - 1)
    if not prompt:
        raise Problem('fork_prefix', '分叉前缀不能为空')
    if len(prompt) + limit > capacity:
        raise Problem('context_capacity', '完整分叉前缀和新增输出超过模型上下文或单轮页池容量')
    return Request(branch_id, prompt, limit, FORWARD_PATIENCE, temperature, seed)


def fork(engine, parent_id, request):
    parent = engine.sequences.get(parent_id)
    if parent is None:
        raise Problem('request_missing', '本次运行没有该父请求', 404)
    if parent.status in TERMINAL:
        raise Problem('terminal', '终止的请求不能分叉', 409)
    if parent.status != 'active':
        raise Problem('not_active', '请求尚未完成预填充，不能分叉', 409)
    if not parent.output:
        raise Problem('empty_prefix', '父请求还没有已生成词元，无可分叉位置', 409)
    if request.id in engine.sequences:
        raise Problem('duplicate_request', '本次运行中已有同编号请求', 409)
    if len(engine.sequences) >= 64:
        raise Problem('requests_full', '本次运行最多登记 64 个请求', 409)
    prefix = parent.request.prompt + tuple(parent.output)
    if request.prompt != prefix:
        raise Problem('fork_prefix', '分支前缀必须等于父请求当前提示与全部已生成词元', 409)
    if len(request.prompt) + request.limit > min(engine.model.context,
                                                 engine.pool.width * engine.pool.limit):
        raise Problem('context_capacity', '完整分叉前缀和新增输出超过模型上下文或单轮页池容量')

    sequence = Sequence(request, engine.tick, parent=parent_id, forked_at=len(parent.output))
    # 父请求此前生成的整页在此刻提升为可共享前缀，半页及之后的上下文仍按私有重建。
    promoted = engine.pool.promote(parent_id, engine.model.signature)
    hits, needed = engine.pool.probe(engine.model.signature, sequence)
    # 只有当步能同时腾出全部所需页才落账，任何容量不足都保持父请求与页池原样。
    evicted = engine.pool.admit(request.id, hits, needed, engine.tick)
    if evicted is None:
        # 容量不足：回滚整页提升，保证失败分叉对父请求和页池完全无副作用。
        engine.pool.demote(promoted)
        raise Problem('page_budget', '页池无法容纳该分叉，请先释放其他请求的页', 409)
    if evicted:
        engine.timeline.add(engine.tick, 'evict', request=request.id, pages=evicted)
    engine.sequences[request.id] = sequence
    engine.active[request.id] = sequence
    engine.timeline.add(
        engine.tick, 'fork', parent=parent_id, request=request.id,
        position=len(parent.output), prefix_length=len(prefix),
        seed=request.seed, temperature=request.temperature, limit=request.limit,
        promoted=promoted, shared_pages=list(hits), needed=needed,
        context_pages=page_count(len(prefix), engine.pool.width))
    fill(engine, sequence, hits)
    return sequence
