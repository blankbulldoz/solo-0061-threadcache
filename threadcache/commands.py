from .faults import Problem
from .fields import identifier, integer, object_fields
from .fork import parse_branch, parse_fork
from .requests import parse_request

MAX_COMMANDS = 192


def normalize(engine, raw):
    object_fields(raw, ('kind',), ('request', 'id', 'steps', 'parent', 'branch'))
    kind = raw['kind']
    if kind == 'submit':
        object_fields(raw, ('kind', 'request'))
        return {'kind': kind, 'request': parse_request(raw['request'], engine.settings, engine.model.context).public()}
    if kind == 'advance':
        object_fields(raw, ('kind', 'steps'))
        return {'kind': kind, 'steps': integer(raw['steps'], 1, 8, '推进步数')}
    if kind == 'cancel':
        object_fields(raw, ('kind', 'id'))
        return {'kind': kind, 'id': identifier(raw['id'], '请求编号')}
    if kind == 'fork':
        parent = identifier(raw['parent'], '父请求编号')
        if 'request' in raw:
            # 规范化重放：分支已携带完整词元前缀。
            request = parse_fork(raw, engine.settings, engine.model)
        else:
            # 线上分叉：前缀取父请求“此刻”的提示加全部已生成词元。
            request = parse_branch(raw, engine.settings, engine.model)
            sequence = engine.sequences.get(parent)
            if sequence is None:
                raise Problem('request_missing', '本次运行没有该父请求', 404)
            object.__setattr__(request, 'prompt',
                               sequence.request.prompt + tuple(sequence.output))
        return {'kind': kind, 'parent': parent, 'request': request.public()}
    raise Problem('command', '未知运行操作')
