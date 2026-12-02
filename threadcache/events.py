from .fields import integer


class Timeline:
    def __init__(self):
        self.rows = []

    def add(self, tick, kind, **payload):
        self.rows.append({'seq': len(self.rows) + 1, 'tick': tick, 'kind': kind, **payload})

    def read(self, after, limit):
        after = integer(after, 0, len(self.rows), '事件游标')
        limit = integer(limit, 1, 200, '事件页大小')
        rows = self.rows[after:after + limit]
        return {'events': rows, 'next': after + len(rows), 'total': len(self.rows),
                'more': after + len(rows) < len(self.rows)}
