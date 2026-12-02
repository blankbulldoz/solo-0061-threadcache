import hashlib

from .kernel import softmax


def _uniform(seed, step):
    raw = hashlib.sha256(f'{seed}:{step}'.encode('ascii')).digest()
    return (int.from_bytes(raw[:8], 'big') >> 11) / (1 << 53)


def choose(logits, temperature, seed, step):
    """A request-local draw stays stable under changes to the schedule."""
    if temperature == 0:
        token = max(range(len(logits)), key=logits.__getitem__)
        return token, softmax(logits)[token]
    # Subtract before dividing and handle temperatures too small to represent a ratio.
    peak = max(logits)
    scores = tuple((value - peak) / temperature for value in logits)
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
