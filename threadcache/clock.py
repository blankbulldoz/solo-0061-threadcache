from .generate import decode_one
from .lifecycle import expire
from .prefill import fill


def _decode_active(engine, budget):
    """Give each decode-ready active request one draw, rotating them in order."""
    used = 0
    decoded = 0
    for owner in tuple(engine.active):
        if used == budget:
            break
        sequence = engine.active[owner]
        if sequence.status != 'active':
            # Still prefilling: it holds its lane but produces no token yet.
            continue
        decode_one(engine, sequence)
        used += 1
        decoded += 1
        if owner in engine.active:
            engine.active.move_to_end(owner)
    return used, decoded


def _continue_prefill(engine, remaining):
    """Split leftovers fairly among admitted prompts that are still short."""
    pending = [owner for owner in engine.active
               if engine.active[owner].status == 'prefilling']
    computed = 0
    left = remaining
    for index, owner in enumerate(pending):
        if left == 0:
            break
        share = left // (len(pending) - index) + (1 if left % (len(pending) - index) else 0)
        sequence = engine.active[owner]
        got, _ = fill(engine, sequence, share)
        computed += got
        left -= got
    return computed


def _admit_waiting(engine, remaining):
    """Strict FIFO: a blocked head stops every request behind it."""
    admitted = 0
    computed = 0
    while engine.waiting:
        owner, sequence = next(iter(engine.waiting.items()))
        hits, needed = engine.pool.probe(engine.model.signature, sequence)
        work = len(sequence.request.prompt) - len(hits) * engine.pool.width
        available = remaining - computed
        if len(engine.active) >= engine.settings.lanes:
            reason = 'lanes'
        elif work > 0 and available == 0:
            reason = 'token_budget'
        else:
            evicted = engine.pool.admit(owner, hits, needed, engine.tick)
            if evicted is None:
                reason = 'page_budget'
            else:
                if evicted:
                    engine.timeline.add(engine.tick, 'evict', request=owner, pages=evicted)
                sequence.reused = len(hits) * engine.pool.width
                sequence.hit_pages = tuple(hits)
                sequence.prefilled = sequence.reused
                sequence.admitted = engine.tick
                got, _ = fill(engine, sequence, min(work, available))
                engine.active[owner] = sequence
                del engine.waiting[owner]
                admitted += 1
                computed += got
                continue
        engine.timeline.add(engine.tick, 'blocked', request=owner, reason=reason,
                            prefill_cost=work, pages_needed=needed)
        break
    return admitted, computed


def advance(engine):
    engine.tick += 1
    expire(engine)
    budget = engine.settings.token_budget
    used, decoded = _decode_active(engine, budget)
    prefill = _continue_prefill(engine, budget - used)
    admitted, admitted_work = _admit_waiting(engine, budget - used - prefill)
    prefill += admitted_work
    engine.timeline.add(engine.tick, 'tick', decoded=decoded, prefill=prefill, admitted=admitted,
                        remaining=budget - used - prefill,
                        materialized=len(engine.pool.pages), reserved=engine.pool.reservations.size())
