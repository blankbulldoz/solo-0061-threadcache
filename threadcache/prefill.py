from .kernel import token_cell


def fill(engine, sequence, chunk):
    """Compute up to ``chunk`` prompt positions, resuming earlier progress."""
    owner = sequence.request.id
    prompt = sequence.request.prompt
    start = sequence.prefilled
    stop = min(len(prompt), start + chunk)
    context = engine.pool.context(owner)
    for offset in range(start, stop):
        token = prompt[offset]
        cell = token_cell(engine.model.weights, context, token)
        engine.pool.append(owner, token, cell, engine.tick,
                           (engine.model.signature, prompt[:offset + 1]))
        context.append(cell)
    computed = stop - start
    first = start == sequence.reused
    sequence.prefilled = stop
    sequence.prefill += computed
    complete = stop == len(prompt)
    if complete:
        sequence.status = 'active'
        sequence.ready = engine.tick
    else:
        sequence.status = 'prefilling'
    engine.timeline.add(engine.tick, 'prefill', request=owner, computed=computed,
                        reused=sequence.reused if first else 0,
                        hit_pages=list(sequence.hit_pages) if first else [],
                        chain=list(engine.pool.chains[owner]), progress=stop,
                        prompt_length=len(prompt), complete=complete, total=sequence.prefill)
    if first:
        sequence.hit_pages = ()
    return computed, complete
