from dataclasses import asdict, dataclass

from .catalog import get_model
from .fields import integer, object_fields


@dataclass(frozen=True)
class Settings:
    model: str
    page_size: int
    pages: int
    lanes: int
    token_budget: int

    def public(self):
        return asdict(self)


def parse_settings(raw):
    object_fields(raw, ('model', 'page_size', 'pages', 'lanes', 'token_budget'))
    return Settings(
        get_model(raw['model']).name,
        integer(raw['page_size'], 2, 8, '每页词元数'),
        integer(raw['pages'], 1, 32, '物理页数'),
        integer(raw['lanes'], 1, 8, '并行请求数'),
        integer(raw['token_budget'], 1, 48, '每步计算预算'),
    )
