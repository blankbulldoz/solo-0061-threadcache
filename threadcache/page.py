from dataclasses import dataclass, field


@dataclass
class Page:
    number: int
    last_use: int
    tokens: list = field(default_factory=list)
    cells: list = field(default_factory=list)
    owners: set = field(default_factory=set)
    prefix: tuple | None = None

    def public(self):
        if self.prefix is None:
            kind = 'private'
        else:
            kind = 'shared' if self.owners else 'idle'
        return {
            'number': self.number, 'kind': kind, 'tokens': self.tokens[:],
            'owners': sorted(self.owners), 'last_use': self.last_use,
            'prefix_length': len(self.prefix[1]) if self.prefix else None,
        }
