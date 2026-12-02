from dataclasses import asdict, dataclass

from .codec import digest
from .words import PIECES


@dataclass(frozen=True)
class Weights:
    embedding: tuple
    position: tuple
    query: tuple
    key: tuple
    value: tuple
    output: tuple
    bias: tuple


def build_weights(seed, width, context):
    state = seed

    def scalars(length):
        nonlocal state
        values = []
        for _ in range(length):
            state = (1664525 * state + 1013904223) % (1 << 32)
            values.append(((state >> 16) % 1025 - 512) / 640)
        return tuple(values)

    def matrix(rows, columns):
        return tuple(scalars(columns) for _ in range(rows))

    count = len(PIECES)
    return Weights(
        matrix(count, width), matrix(context, width),
        matrix(width, width), matrix(width, width), matrix(width, width),
        matrix(count, width), (0.10,) + scalars(count - 1),
    )


def identity(weights):
    return digest({'kernel': 'causal-dot-v1', 'pieces': PIECES, 'weights': asdict(weights)})
