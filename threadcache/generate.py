from .kernel import token_cell
from .lifecycle import finish
from .sampler import choose
from .words import EOS, PIECES


def settle(engine, sequence, token, probability, cell=None):
    """Record one sampled token; commit its cell unless the request ends.

    A speculative round passes the already evaluated cell so accepted
    positions are committed without being computed a second time.
    """
    request = sequence.request
    event = {'request': request.id, 'draw': sequence.draws, 'position': len(sequence.output),
             'token': token, 'piece': PIECES[token], 'probability': round(probability, 12)}
    engine.timeline.add(engine.tick, 'decode', **event)
    if token == EOS:
        finish(engine, sequence, 'completed', 'eos')
        return False
    sequence.output.append(token)
    if len(sequence.output) == request.limit:
        finish(engine, sequence, 'completed', 'limit')
        return False
    if cell is None:
        context = engine.pool.context(request.id)
        cell = token_cell(engine.model.weights, context, token)
        sequence.work.target_positions += 1
    engine.pool.append(request.id, token, cell, engine.tick)
    return True


def decode_one(engine, sequence):
    request = sequence.request
    context = engine.pool.context(request.id)
    token, probability = choose(context[-1].logits, request.temperature, request.seed, sequence.draws)
    sequence.draws += 1
    settle(engine, sequence, token, probability)
