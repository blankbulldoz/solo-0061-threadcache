import hashlib
import math

from .kernel import softmax


def _uniform(seed, step):
    raw = hashlib.sha256(f'{seed}:{step}'.encode('ascii')).digest()
    return (int.from_bytes(raw[:8], 'big') >> 11) / (1 << 53)


def choose(logits, temperature, seed, step, allow=None):
    """A request-local draw stays stable under changes to the schedule.

    ``allow`` 为 None 时走与基线完全一致的全词元路径；传入词元编号集合时，
    只在允许续写内按原温度做同一抽彩位置的确定性抽样（不允许的词元概率为 0）。
    """
    if allow is None:
        if temperature == 0:
            token = max(range(len(logits)), key=logits.__getitem__)
            return token, softmax(logits)[token]
        # Subtract before dividing and handle temperatures too small to represent a ratio.
        peak = max(logits)
        scores = tuple((value - peak) / temperature for value in logits)
        probabilities = softmax(scores)
    else:
        allowed = tuple(sorted(allow))
        allowed_set = frozenset(allowed)
        if temperature == 0:
            # 温度零在允许集合内取最高项，同分取编号最小项（allowed 已升序）。
            token = max(allowed, key=logits.__getitem__)
            masked = tuple(value if index in allowed_set else -math.inf
                           for index, value in enumerate(logits))
            return token, softmax(masked)[token]
        peak = max(logits)
        scores = tuple(((value - peak) / temperature) if index in allowed_set else -math.inf
                       for index, value in enumerate(logits))
        probabilities = softmax(scores)

    residual = _uniform(seed, step)
    last = 0
    for token, probability in enumerate(probabilities):
        if probability:
            last = token
        if residual < probability:
            return token, probability
        residual -= probability
    return last, probabilities[last]
