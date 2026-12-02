from .kernel import token_cell
from .lifecycle import finish
from .sampler import choose
from .words import EOS, PIECES


def decode_one(engine, sequence):
    request = sequence.request
    context = engine.pool.context(request.id)
    token, probability = choose(context[-1].logits, request.temperature, request.seed, sequence.draws)
    sequence.draws += 1
    event = {'request': request.id, 'draw': sequence.draws, 'position': len(sequence.output),
             'token': token, 'piece': PIECES[token], 'probability': round(probability, 12)}
    engine.timeline.add(engine.tick, 'decode', **event)
    if token == EOS:
        finish(engine, sequence, 'completed', 'eos')
        return
    sequence.output.append(token)
    if len(sequence.output) == request.limit:
        finish(engine, sequence, 'completed', 'limit')
        return
    cell = token_cell(engine.model.weights, context, token)
    engine.pool.append(request.id, token, cell, engine.tick)
