from .generate import decode_one
from .lifecycle import expire
from .prefill import fill
from .speculation import decode_speculative


def _decode(engine, sequence):
    if engine.settings.speculation:
        decode_speculative(engine, sequence)
    else:
        decode_one(engine, sequence)


def _admit_waiting(engine, remaining):
    admitted = 0
    cost = 0
    for owner, sequence in tuple(engine.waiting.items()):
        hits, needed = engine.pool.probe(engine.model.signature, sequence)
        work = len(sequence.request.prompt) - len(hits) * engine.pool.width
        if len(engine.active) == engine.settings.lanes:
            reason = 'lanes'
        elif work > remaining - cost:
            reason = 'token_budget'
        else:
            evicted = engine.pool.admit(owner, hits, needed, engine.tick)
            if evicted is not None:
                if evicted:
                    engine.timeline.add(engine.tick, 'evict', request=owner, pages=evicted)
                fill(engine, sequence, hits)
                engine.active[owner] = sequence
                del engine.waiting[owner]
                admitted += 1
                cost += work
                continue
            reason = 'page_budget'
        engine.timeline.add(engine.tick, 'blocked', request=owner, reason=reason,
                            prefill_cost=work, pages_needed=needed)
        break
    return admitted, cost


def advance(engine):
    engine.tick += 1
    expire(engine)
    budget = engine.settings.token_budget
    ready = tuple(engine.active)[:budget]
    for owner in ready:
        sequence = engine.active[owner]
        _decode(engine, sequence)
        if owner in engine.active:
            engine.active.move_to_end(owner)
    admitted, prefill = _admit_waiting(engine, budget - len(ready))
    engine.timeline.add(engine.tick, 'tick', decoded=len(ready), prefill=prefill, admitted=admitted,
                        remaining=budget - len(ready) - prefill,
                        materialized=len(engine.pool.pages), reserved=engine.pool.reservations.size())
