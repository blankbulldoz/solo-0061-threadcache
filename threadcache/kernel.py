import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Cell:
    key: tuple
    value: tuple
    logits: tuple


def dot(a, b):
    return math.fsum(x * y for x, y in zip(a, b))


def softmax(scores):
    peak = max(scores)
    weights = tuple(math.exp(value - peak) for value in scores)
    total = math.fsum(weights)
    return tuple(value / total for value in weights)


def token_cell(weights, context, token):
    """One actual causal attention position; earlier rows use cached key/value projections."""
    source = tuple(a + b for a, b in zip(weights.embedding[token], weights.position[len(context)]))
    query = tuple(dot(row, source) for row in weights.query)
    key = tuple(dot(row, source) for row in weights.key)
    value = tuple(dot(row, source) for row in weights.value)
    keys = [cell.key for cell in context] + [key]
    values = [cell.value for cell in context] + [value]
    scale = math.sqrt(len(query))
    attn = softmax(tuple(dot(query, row) / scale for row in keys))
    mixed = tuple(math.fsum(w * v for w, v in zip(attn, column)) for column in zip(*values))
    hidden = tuple(math.tanh(local + context_part) for local, context_part in zip(source, mixed))
    logits = tuple(dot(row, hidden) + bias for row, bias in zip(weights.output, weights.bias))
    return Cell(key, value, logits)
