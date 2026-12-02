from .kernel import token_cell


def fill(engine, sequence, hits):
    owner = sequence.request.id
    prompt = sequence.request.prompt
    used = len(hits) * engine.pool.width
    context = engine.pool.context(owner)
    for offset in range(used, len(prompt)):
        token = prompt[offset]
        cell = token_cell(engine.model.weights, context, token)
        engine.pool.append(owner, token, cell, engine.tick,
                           (engine.model.signature, prompt[:offset + 1]))
        context.append(cell)
    sequence.status = 'active'
    sequence.admitted = engine.tick
    sequence.prefill = len(prompt) - used
    sequence.reused = used
    engine.timeline.add(engine.tick, 'prefill', request=owner, computed=sequence.prefill,
                        reused=used, hit_pages=hits, chain=list(engine.pool.chains[owner]))
