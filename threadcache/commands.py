from .faults import Problem
from .fields import identifier, integer, object_fields
from .requests import parse_request

MAX_COMMANDS = 192


def normalize(engine, raw):
    object_fields(raw, ('kind',), ('request', 'id', 'steps'))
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
    raise Problem('command', '未知运行操作')
