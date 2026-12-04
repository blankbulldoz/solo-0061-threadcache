from .requests import TERMINAL


def finish(engine, sequence, status, reason):
    assert status in TERMINAL and sequence.status not in TERMINAL
    owner = sequence.request.id
    engine.waiting.pop(owner, None)
    engine.active.pop(owner, None)
    freed, returned = engine.pool.release(owner, engine.tick)
    sequence.status = status
    sequence.ended = engine.tick
    sequence.reason = reason
    engine.timeline.add(engine.tick, status, request=owner, reason=reason,
                        freed=freed, returned=returned, output=list(sequence.output),
                        prompt_progress=sequence.prefilled, prefilled=sequence.prefill)


def expire(engine):
    for sequence in tuple(engine.waiting.values()):
        if engine.tick >= sequence.deadline:
            finish(engine, sequence, 'expired', 'queue_deadline')
