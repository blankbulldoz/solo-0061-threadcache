from collections import Counter
from dataclasses import asdict, dataclass, field

from .faults import Problem
from .fields import decimal, identifier, integer, object_fields
from .stops import parse_stop_strings
from .words import prompt_ids, text

TERMINAL = frozenset({'completed', 'cancelled', 'expired'})


@dataclass(frozen=True)
class Request:
    id: str
    prompt: tuple
    limit: int
    patience: int
    temperature: float = 0.0
    seed: int = 0
    stop: tuple = ()

    def public(self):
        result = asdict(self)
        result['prompt'] = list(self.prompt)
        result['stop'] = list(self.stop)
        return result


@dataclass
class Sequence:
    request: Request
    submitted: int
    status: str = 'queued'
    admitted: int | None = None
    ended: int | None = None
    reason: str | None = None
    output: list = field(default_factory=list)
    draws: int = 0
    produced: int = 0
    prefill: int = 0
    reused: int = 0
    stop_info: dict | None = None
    gate: object = None

    @property
    def deadline(self):
        return self.submitted + self.request.patience

    def public(self):
        gate = self.gate.snapshot() if self.gate is not None else {
            'strings': list(self.request.stop), 'held': [], 'held_text': '', 'waiting': False}
        return {
            **self.request.public(), 'status': self.status, 'submitted': self.submitted,
            'admitted': self.admitted, 'deadline': self.deadline, 'ended': self.ended,
            'reason': self.reason, 'output': self.output[:], 'text': text(self.output),
            'draws': self.draws, 'produced': self.produced, 'prefill': self.prefill,
            'reused': self.reused, 'held': gate['held'], 'held_text': gate['held_text'],
            'stop_waiting': gate['waiting'], 'stop_match': self.stop_info,
        }


def parse_request(raw, settings, context):
    object_fields(raw, ('id', 'prompt', 'limit', 'patience'),
                  ('temperature', 'seed', 'stop', 'stop_strings'))
    stop = parse_stop_strings(raw.get('stop', raw.get('stop_strings')))
    request = Request(
        identifier(raw['id'], '请求编号'),
        prompt_ids(raw['prompt'], min(context, settings.token_budget)),
        integer(raw['limit'], 1, context - 1, '最大生成词元数'),
        integer(raw['patience'], 2, 64, '排队期限'),
        decimal(raw.get('temperature', 0), 0, 2, '温度'),
        integer(raw.get('seed', 0), 0, 2**32 - 1, '随机种子'),
        stop,
    )
    if len(request.prompt) + request.limit > min(context, settings.page_size * settings.pages):
        raise Problem('context_capacity', '完整提示和最大输出超过模型上下文或单轮页池容量')
    return request


def counts(sequences):
    totals = Counter(seq.status for seq in sequences)
    return {key: totals[key] for key in ('queued', 'active', 'completed', 'cancelled', 'expired')}
