from urllib.parse import parse_qs, urlsplit

from .archive import verify
from .demo import public_catalog
from .faults import Problem
from .fields import identifier


def parameters(query):
    try:
        raw = parse_qs(query, keep_blank_values=True, max_num_fields=4, strict_parsing=True)
        if set(raw) - {'after', 'limit'} or any(len(values) != 1 for values in raw.values()):
            raise ValueError
        return {key: int(values[0]) for key, values in raw.items()}
    except ValueError as exc:
        raise Problem('query', '仅接受单值整数 after 和 limit', 400) from exc


def route_request(service, method, target, body=None):
    try:
        parts = urlsplit(target)
    except ValueError as exc:
        raise Problem('route', '地址格式无效', 400) from exc
    path = parts.path
    if method == 'GET':
        if path == '/api/catalog':
            return 200, public_catalog()
        if path == '/api/runs':
            return 200, {'runs': service.list_runs()}
    if method == 'POST':
        if path == '/api/runs':
            return 201, service.create(body)
        if path == '/api/demo':
            return 201, service.create(body, demo_mode=True)
        if path == '/api/replay':
            return 200, verify(body)
    segments = path.split('/')
    if segments[:3] == ['', 'api', 'runs'] and len(segments) in (4, 5):
        name = identifier(segments[3], '运行编号')
        if len(segments) == 4 and method == 'GET':
            return 200, service.inspect(name)
        if len(segments) == 5:
            action = segments[4]
            if (method, action) == ('POST', 'commands'):
                return 200, service.change(name, body)
            if (method, action) == ('GET', 'events'):
                return 200, service.events(name, **{'after': 0, 'limit': 100, **parameters(parts.query)})
            if (method, action) == ('GET', 'subscriptions'):
                return 200, service.subscriptions(name)
            if (method, action) == ('GET', 'archive'):
                return 200, service.export(name)
    raise Problem('route', '找不到该服务入口', 404)
