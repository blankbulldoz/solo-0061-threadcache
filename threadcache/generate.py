from .kernel import token_cell
from .lifecycle import finish
from .sampler import choose
from .stops import StopGate
from .words import EOS, PIECES


def _emit_gate_events(engine, sequence, events):
    for kind, payload in events:
        engine.timeline.add(engine.tick, kind, request=sequence.request.id, **payload)


def _publish(sequence, tokens):
    sequence.output.extend(tokens)


def decode_one(engine, sequence):
    request = sequence.request
    context = engine.pool.context(request.id)
    token, probability = choose(context[-1].logits, request.temperature, request.seed, sequence.draws)
    sequence.draws += 1
    engine.timeline.add(engine.tick, 'decode', request=request.id, draw=sequence.draws,
                        position=len(sequence.output),
                        token=token, piece=PIECES[token], probability=round(probability, 12))
    if sequence.gate is None:
        sequence.gate = StopGate(request.stop)
    gate = sequence.gate

    if token == EOS:
        # EOS 自身不进可见输出；它也是候选窗口的关闭信号：等待中的短串
        # 按最长匹配契约收尾，半截前缀则放行成普通文本。
        decision = gate.close('eos')
        _publish(sequence, decision.visible)
        _emit_gate_events(engine, sequence, decision.events)
        if decision.action == 'hit':
            finish(engine, sequence, 'completed', 'stop', stop=decision.hit)
        else:
            finish(engine, sequence, 'completed', 'eos')
        return

    sequence.produced += 1
    decision = gate.feed(token)
    _publish(sequence, decision.visible)
    _emit_gate_events(engine, sequence, decision.events)
    if decision.action == 'hit':
        finish(engine, sequence, 'completed', 'stop', stop=decision.hit)
        return

    if sequence.produced >= request.limit:
        # 配额按已生成的可见字符词元计数（含扣在候选窗口里的词元）。
        closure = gate.close('limit')
        _publish(sequence, closure.visible)
        _emit_gate_events(engine, sequence, closure.events)
        if closure.action == 'hit':
            finish(engine, sequence, 'completed', 'stop', stop=closure.hit)
        else:
            finish(engine, sequence, 'completed', 'limit')
        return

    cell = token_cell(engine.model.weights, context, token)
    engine.pool.append(request.id, token, cell, engine.tick)
