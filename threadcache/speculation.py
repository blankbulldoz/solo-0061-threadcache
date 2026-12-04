from .generate import settle
from .kernel import token_cell
from .sampler import choose


def _draft(engine, sequence, count):
    """Propose count tokens with the draft model from its private cell cache.

    Draft draws reuse the request seed at the target's upcoming draw positions,
    so a well-aligned draft model anticipates the target's own samples. The
    draft never stops early: candidates may cross EOS, and verification is
    responsible for discarding whatever follows an accepted terminator.
    """
    request = sequence.request
    weights = engine.draft_model.weights
    work = sequence.work
    if sequence.draft_cells is None:
        sequence.draft_cells = []
        for token in (*request.prompt, *sequence.output):
            sequence.draft_cells.append(token_cell(weights, sequence.draft_cells, token))
            work.draft_positions += 1
    working = list(sequence.draft_cells)
    drafts, pending = [], []
    for offset in range(count):
        token, _ = choose(working[-1].logits, request.temperature, request.seed,
                          sequence.draws + offset)
        cell = token_cell(weights, working, token)
        work.draft_positions += 1
        working.append(cell)
        drafts.append(token)
        pending.append(cell)
    return drafts, pending


def _grow_draft_cache(engine, sequence, token):
    cell = token_cell(engine.draft_model.weights, sequence.draft_cells, token)
    sequence.draft_cells.append(cell)
    sequence.work.draft_positions += 1


def decode_speculative(engine, sequence):
    """One verification round: the draft model proposes, the target checks.

    Every check samples the target with the request's own seed and draw
    position, so emitted tokens, draw counts and finish reasons match a plain
    target run exactly. Accepted positions are committed with the cells the
    target already evaluated; rejected candidates never touch the pool.
    """
    request = sequence.request
    work = sequence.work
    count = min(engine.settings.speculation.length, request.limit - len(sequence.output))
    drafts, pending = _draft(engine, sequence, count)
    context = engine.pool.context(request.id)
    working = list(context)
    evaluated = []
    for token in drafts:
        cell = token_cell(engine.model.weights, working, token)
        work.target_positions += 1
        evaluated.append(cell)
        working.append(cell)
    work.rounds += 1
    matched = 0
    discarded = []
    logits = context[-1].logits
    index = 0
    while index < len(drafts):
        sample, probability = choose(logits, request.temperature, request.seed, sequence.draws)
        sequence.draws += 1
        work.checks += 1
        if sample != drafts[index]:
            # The target's own sample replaces the candidate; the rest of the
            # candidate tail is discarded unchecked and stays out of the pool.
            discarded = drafts[index:]
            if settle(engine, sequence, sample, probability):
                _grow_draft_cache(engine, sequence, sample)
            break
        work.matched += 1
        matched += 1
        if not settle(engine, sequence, drafts[index], probability, cell=evaluated[index]):
            # An accepted EOS or the output quota ends the request; any
            # remaining candidates are discarded unchecked.
            discarded = drafts[index + 1:]
            break
        sequence.draft_cells.append(pending[index])
        logits = evaluated[index].logits
        index += 1
    else:
        # Every candidate matched and quota remains: take the bonus token the
        # plain run would draw from the last evaluated position.
        sample, probability = choose(logits, request.temperature, request.seed, sequence.draws)
        sequence.draws += 1
        work.bonus += 1
        if settle(engine, sequence, sample, probability):
            _grow_draft_cache(engine, sequence, sample)
    engine.timeline.add(engine.tick, 'speculation', request=request.id, round=work.rounds,
                        drafted=drafts, matched=matched, discarded=discarded)
