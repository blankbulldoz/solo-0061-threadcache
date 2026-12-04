from collections import OrderedDict

from .catalog import get_model
from .clock import advance
from .commands import normalize
from .events import Timeline
from .faults import Problem
from . import fork as fork_domain
from .lifecycle import finish
from .pool import Pool
from .requests import Request, Sequence, TERMINAL, counts


class Engine:
    def __init__(self, settings):
        self.settings = settings
        self.model = get_model(settings.model)
        self.pool = Pool(settings)
        self.timeline = Timeline()
        self.tick = 0
        self.sequences = {}
        self.waiting = {}
        self.active = OrderedDict()
        self.timeline.add(0, 'opened', model=settings.model, signature=self.model.signature)

    def apply(self, raw):
        command = normalize(self, raw)
        kind = command['kind']
        if kind == 'submit':
            fields = command['request']
            self.submit(Request(**{**fields, 'prompt': tuple(fields['prompt'])}))
        elif kind == 'cancel':
            self.cancel(command['id'])
        elif kind == 'fork':
            fields = command['request']
            branch = Request(**{**fields, 'prompt': tuple(fields['prompt'])})
            fork_domain.fork(self, command['parent'], branch)
        else:
            for _ in range(command['steps']):
                advance(self)
        return command

    def submit(self, request):
        if request.id in self.sequences:
            raise Problem('duplicate_request', '本次运行中已有同编号请求', 409)
        if len(self.sequences) >= 64:
            raise Problem('requests_full', '本次运行最多登记 64 个请求', 409)
        sequence = Sequence(request, self.tick)
        self.sequences[request.id] = sequence
        self.waiting[request.id] = sequence
        self.timeline.add(self.tick, 'queued', request=request.id, deadline=sequence.deadline)

    def cancel(self, owner):
        sequence = self.sequences.get(owner)
        if sequence is None:
            raise Problem('request_missing', '本次运行没有该请求', 404)
        if sequence.status in TERMINAL:
            raise Problem('terminal', '请求已经终止', 409)
        finish(self, sequence, 'cancelled', 'operator')

    def snapshot(self):
        return {'tick': self.tick, 'settings': self.settings.public(), 'model': self.model.public(),
                'counts': counts(self.sequences.values()), 'pool': self.pool.public(),
                'requests': [sequence.public() for sequence in self.sequences.values()],
                'event_count': len(self.timeline.rows)}
