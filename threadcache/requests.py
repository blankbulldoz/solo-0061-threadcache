from collections import Counter
from dataclasses import asdict, dataclass, field

from .constraints import Constraint, parse_constraint
from .faults import Problem
from .fields import decimal, identifier, integer, object_fields
from .words import prompt_ids, text

TERMINAL = frozenset({'completed', 'cancelled', 'expired', 'infeasible'})


@dataclass(frozen=True)
class Request:
    id: str
    prompt: tuple
    limit: int
    patience: int
    temperature: float = 0.0
    seed: int = 0
    constraint: Constraint | None = None

    def public(self):
        result = asdict(self)
        result['prompt'] = list(self.prompt)
        # asdict 会深拷贝编译后的约束对象；这里改写成可持久化的规范化 wire 数据。
        result['constraint'] = self.constraint.public() if self.constraint is not None else None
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
    prefill: int = 0
    reused: int = 0
    markers: list = field(default_factory=list)

    @property
    def deadline(self):
        return self.submitted + self.request.patience

    def public(self):
        return {
            **self.request.public(), 'status': self.status, 'submitted': self.submitted,
            'admitted': self.admitted, 'deadline': self.deadline, 'ended': self.ended,
            'reason': self.reason, 'output': self.output[:], 'text': text(self.output),
            'draws': self.draws, 'prefill': self.prefill, 'reused': self.reused,
            'markers': self.markers[:],
        }


def parse_request(raw, settings, context):
    object_fields(raw, ('id', 'prompt', 'limit', 'patience'),
                  ('temperature', 'seed', 'constraint'))
    constraint = parse_constraint(raw.get('constraint'))
    request = Request(
        identifier(raw['id'], '请求编号'),
        prompt_ids(raw['prompt'], min(context, settings.token_budget)),
        integer(raw['limit'], 1, context - 1, '最大生成词元数'),
        integer(raw['patience'], 2, 64, '排队期限'),
        decimal(raw.get('temperature', 0), 0, 2, '温度'),
        integer(raw.get('seed', 0), 0, 2**32 - 1, '随机种子'),
        constraint,
    )
    if constraint is not None and constraint.shortest_length() > request.limit:
        raise Problem(
            'constraint_infeasible',
            f'结构约束最短完整输出需要 {constraint.shortest_length()} 个可见词元，'
            f'超过输出配额 {request.limit}，本提交不存在可行结构',
            422,
        )
    if len(request.prompt) + request.limit > min(context, settings.page_size * settings.pages):
        raise Problem('context_capacity', '完整提示和最大输出超过模型上下文或单轮页池容量')
    return request


def counts(sequences):
    totals = Counter(seq.status for seq in sequences)
    return {key: totals[key] for key in
            ('queued', 'active', 'completed', 'cancelled', 'expired', 'infeasible')}
