from .kernel import token_cell
from .lifecycle import finish
from .sampler import choose
from .words import EOS, PIECES


def decode_one(engine, sequence):
    request = sequence.request
    context = engine.pool.context(request.id)
    constraint_info = None
    allow = None
    if request.constraint is not None:
        constraint_info = request.constraint.options(sequence.output, request.limit)
        allow = constraint_info['allowed']
        if not allow:
            # 提交前已做最短结构配额预检，正常路径不会到达；这是防御性的可观察终态。
            engine.timeline.add(engine.tick, 'constraint_dead_end', request=request.id,
                                output=list(sequence.output))
            finish(engine, sequence, 'infeasible', 'constraint_dead_end')
            return
    token, probability = choose(context[-1].logits, request.temperature, request.seed,
                                sequence.draws, allow=allow)
    sequence.draws += 1
    event = {'request': request.id, 'draw': sequence.draws, 'position': len(sequence.output),
             'token': token, 'piece': PIECES[token], 'probability': round(probability, 12)}
    if constraint_info is not None:
        event['constraint'] = {
            'terminal': constraint_info['terminal'],
            'remaining': constraint_info['remaining'],
            'structure_count': constraint_info['structure_count'],
            'local_allowed': list(constraint_info['local_allowed']),
            'allowed': list(constraint_info['allowed']),
            'quota_blocked': constraint_info['quota_blocked'],
        }
    engine.timeline.add(engine.tick, 'decode', **event)
    if token == EOS:
        if request.constraint is not None:
            sequence.markers = request.constraint.matches(sequence.output)
        finish(engine, sequence, 'completed', 'eos')
        return
    sequence.output.append(token)
    if len(sequence.output) == request.limit:
        if request.constraint is not None:
            sequence.markers = request.constraint.matches(sequence.output)
        finish(engine, sequence, 'completed', 'limit')
        return
    cell = token_cell(engine.model.weights, context, token)
    engine.pool.append(request.id, token, cell, engine.tick)
