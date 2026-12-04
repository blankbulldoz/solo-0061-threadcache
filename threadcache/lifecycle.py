from .requests import TERMINAL


def finish(engine, sequence, status, reason, stop=None):
    assert status in TERMINAL and sequence.status not in TERMINAL
    owner = sequence.request.id
    engine.waiting.pop(owner, None)
    engine.active.pop(owner, None)
    freed, returned = engine.pool.release(owner, engine.tick)
    sequence.status = status
    sequence.ended = engine.tick
    sequence.reason = reason
    if stop is not None:
        sequence.stop_info = stop.public()
    held = list(sequence.gate.held) if sequence.gate is not None else []
    engine.timeline.add(engine.tick, status, request=owner, reason=reason,
                        freed=freed, returned=returned, output=list(sequence.output),
                        held=held, stop=sequence.stop_info)


def expire(engine):
    for sequence in tuple(engine.waiting.values()):
        if engine.tick >= sequence.deadline:
            finish(engine, sequence, 'expired', 'queue_deadline')
