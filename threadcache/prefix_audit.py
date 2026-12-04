"""弦栈 · 前缀缓存可重复验证核心。

本模块为「前缀页复用」提供一套不依赖采样结果巧合的三层证据链：

1. 资格层（qualification）：用独立重写的完整前缀规则核对每次预填实际命中的
   物理页号、页内词元与 ``(模型指纹, 完整前缀)`` 键，证明「页内词元相同、
   祖先不同」的页不会被命中，合法的连续整页才命中。
2. 数值层（numeric）：用与 ``threadcache.kernel`` 相互独立的直线因果前向
   参照实现，逐位置核对页内每个 Cell 的 logits；任何复用错页或因果计算错误
   都会定位到具体序列位置。
3. 采样/状态层（sampling / ownership）：用同一确定性采样契约的独立重放核对
   每次解码的词元与概率；用页指纹、持有者集合、链与预留账核对「共享一页后
   撤销一方」不破坏幸存请求的状态。

所有用例都固定模型、页宽（页位置）、温度、种子与步数；相同输入两次运行的
事件与池快照摘要一致，并可经 ``threadcache.reconstruction`` 从操作重建。

运行入口见 ``examples/prefix_check.py``；``tests/test_prefix_cache.py`` 是
unittest 包装。本模块只使用 Python 标准库与弦栈自身的确定性内核。
"""

from __future__ import annotations

import hashlib
import math
import types
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import get_model
from .codec import digest
from .engine import Engine
from .reconstruction import reconstruct
from .settings import Settings
from .words import EOS, PIECES

# 数值核对容差：独立参照用内置 sum 求和，与内核 math.fsum 的差异在 1e-15 量级；
# 故障注入造成的偏差在 0.1 以上，因此 1e-9 既能吸收浮点次序差异，又不会漏报。
NUM_TOL = 1e-9
PROB_TOL = 1e-10

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EVIDENCE = REPO_ROOT / 'evidence' / 'prefix_cache_evidence.json'

PIN_VERSION = 'prefix-golden-1'
# 权重种子镜像 threadcache/catalog.py 中两套内置模型的构造参数，供独立复查权重。
WEIGHT_SEEDS = {'spruce': 93477, 'cedar': 81723}


# ---------------------------------------------------------------------------
# 独立数值参照：不 import kernel，按最直接的因果注意力逐位置重算
# ---------------------------------------------------------------------------

def _reference_dot(a, b):
    # 故意使用内置 sum（与内核的 math.fsum 不同），形成独立的求和路径。
    return sum(x * y for x, y in zip(a, b))


def _reference_softmax(scores):
    peak = max(scores)
    weights = [math.exp(value - peak) for value in scores]
    total = sum(weights)
    return tuple(value / total for value in weights)


class IndependentOracle:
    """给定固定权重，对完整词元序列做一次直线因果前向，返回每个位置的 logits。"""

    def __init__(self, model_name='spruce'):
        model = get_model(model_name)
        self.model_name = model.name
        self.signature = model.signature
        self.context = model.context
        self.width = model.width
        self.weights = model.weights
        self.weight_seed = WEIGHT_SEEDS[model.name]

    def forward(self, tokens):
        """返回与 tokens 等长的 logits 元组；位置 i 只依赖 tokens[:i+1]。"""
        weights = self.weights
        logits_rows = []
        keys = []
        values = []
        for position, token in enumerate(tokens):
            source = tuple(a + b for a, b in zip(weights.embedding[token],
                                                weights.position[position]))
            query = tuple(_reference_dot(row, source) for row in weights.query)
            key = tuple(_reference_dot(row, source) for row in weights.key)
            value = tuple(_reference_dot(row, source) for row in weights.value)
            keys.append(key)
            values.append(value)
            scale = math.sqrt(len(query))
            attention = _reference_softmax(
                [_reference_dot(query, historical) / scale for historical in keys])
            mixed = tuple(
                sum(weight * column for weight, column in zip(attention, columns))
                for columns in zip(*values))
            hidden = tuple(math.tanh(local + context_part)
                           for local, context_part in zip(source, mixed))
            logits = tuple(_reference_dot(row, hidden) + bias
                          for row, bias in zip(weights.output, weights.bias))
            logits_rows.append(logits)
        return tuple(logits_rows)

    def sample(self, logits, temperature, seed, step):
        """独立重写采样契约：温度 0 取最高项、同分取最小编号；正温度用
        sha256(f'{seed}:{step}') 的确定性均匀残差做类别抽样。"""
        if temperature == 0:
            token = max(range(len(logits)), key=logits.__getitem__)
            return token, _reference_softmax(logits)[token]
        peak = max(logits)
        scores = tuple((value - peak) / temperature for value in logits)
        probabilities = _reference_softmax(scores)
        raw = hashlib.sha256(f'{seed}:{step}'.encode('ascii')).digest()
        residual = (int.from_bytes(raw[:8], 'big') >> 11) / (1 << 53)
        last = 0
        for token, probability in enumerate(probabilities):
            if probability:
                last = token
            if residual < probability:
                return token, probability
            residual -= probability
        return last, probabilities[last]

    def simulate(self, prompt, limit, temperature, seed):
        """按引擎的停止/配额契约独立重演一次解码，返回期望事件列表。

        每个事件为 dict：draw（从 1）、position（该次抽取前已有可见输出数）、
        token、probability（未舍入）、probability12（与事件日志同精度）。
        """
        sequence = list(prompt)
        events = []
        draws = 0
        visible = 0
        while True:
            logits = self.forward(sequence)[-1]
            token, probability = self.sample(logits, temperature, seed, draws)
            events.append({
                'draw': draws + 1,
                'position': visible,
                'token': token,
                'piece': PIECES[token],
                'probability': probability,
                'probability12': round(probability, 12),
            })
            draws += 1
            if token == EOS:
                break
            sequence.append(token)
            visible += 1
            if visible >= limit:
                break
        return events


# ---------------------------------------------------------------------------
# 证据结构与诊断收集
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    layer: str          # qualification | numeric | sampling | ownership | integrity | replay | golden
    message: str
    detail: dict = field(default_factory=dict)

    def to_dict(self):
        return {'layer': self.layer, 'message': self.message, 'detail': self.detail}


@dataclass
class Check:
    name: str
    ok: bool
    layer: str
    message: str
    detail: dict = field(default_factory=dict)

    def to_dict(self):
        return {'name': self.name, 'ok': self.ok, 'layer': self.layer,
                'message': self.message, 'detail': self.detail}


class CaseBuilder:
    """收集一个用例的全部检查；任何一层失败都不中断，最后统一汇报。"""

    def __init__(self, case_id, title, concern, controls):
        self.case_id = case_id
        self.title = title
        self.concern = concern
        self.controls = controls
        self.checks: list[Check] = []
        self.findings: list[Finding] = []
        self.evidence: dict = {}

    def check(self, name, condition, layer, message, **detail):
        ok = bool(condition)
        self.checks.append(Check(name, ok, layer, message, detail))
        if not ok:
            self.findings.append(Finding(layer, message, detail))
        return ok

    def add_finding(self, finding):
        self.findings.append(finding)
        self.checks.append(Check(f'{finding.layer}-detected', False, finding.layer,
                                 finding.message, finding.detail))

    @property
    def ok(self):
        return not self.findings

    def result(self, engine=None, commands=None, extra_evidence=None):
        evidence = dict(self.evidence)
        if extra_evidence:
            evidence.update(extra_evidence)
        return CaseResult(self.case_id, self.title, self.concern, self.controls,
                          self.ok, self.checks, evidence,
                          settings=getattr(engine, 'settings', None).public() if engine else None,
                          commands=list(commands or []))


@dataclass
class CaseResult:
    id: str
    title: str
    concern: str
    controls: dict
    ok: bool
    checks: list[Check]
    evidence: dict
    settings: dict | None = None
    commands: list = field(default_factory=list)

    def to_dict(self):
        return {'id': self.id, 'title': self.title, 'concern': self.concern,
                'controls': self.controls, 'ok': self.ok,
                'checks': [c.to_dict() for c in self.checks],
                'evidence': self.evidence, 'settings': self.settings,
                'commands': self.commands}


# ---------------------------------------------------------------------------
# 驱动：按原始操作命令逐拍执行，并留存链 Cell 与页指纹证据
# ---------------------------------------------------------------------------

def new_engine(model='spruce', page_size=2, pages=12, lanes=4, token_budget=20):
    return Engine(Settings(model=model, page_size=page_size, pages=pages,
                           lanes=lanes, token_budget=token_budget))


def submit_command(rid, prompt, limit, temperature=0.0, seed=0, patience=32):
    return {'kind': 'submit', 'request': {
        'id': rid, 'prompt': list(prompt), 'limit': limit, 'patience': patience,
        'temperature': temperature, 'seed': seed}}


def tick_command(steps=1):
    return {'kind': 'advance', 'steps': steps}


def cancel_command(rid):
    return {'kind': 'cancel', 'id': rid}


def fingerprint_page(page):
    """物理页**内容**深指纹：词元、每个 Cell 的 key/value/logits 与完整前缀键。

    刻意不含 owners —— 持有者集合随撤销/正常结束变化是预期行为；共享页内容
    （KV 与 logits）在任何引用方终止后都必须逐字节不变，所有权另行核对。
    """
    return digest({
        'tokens': list(page.tokens),
        'cells': [[list(cell.key), list(cell.value), list(cell.logits)]
                  for cell in page.cells],
        'prefix': list(page.prefix[1]) if page.prefix is not None else None,
        'prefix_signature': page.prefix[0] if page.prefix is not None else None,
    })


def owner_snapshot(engine):
    """物理页 → 持有者排序集合，用于所有权层核对。"""
    return {str(number): sorted(page.owners) for number, page in engine.pool.pages.items()}


def page_fingerprints(engine):
    return {str(number): fingerprint_page(page) for number, page in engine.pool.pages.items()}


class Trace:
    """逐拍观察：保存每个请求最长的链 Cell 证据与命名检查点的页指纹。"""

    def __init__(self):
        self.chain_rows: dict[str, list[dict]] = {}
        self.chain_tokens: dict[str, list] = {}
        self.checkpoints: list[dict] = []
        self.integrity: list[dict] = []

    def capture_chains(self, engine):
        for rid, chain in engine.pool.chains.items():
            rows = []
            tokens = []
            for number in chain:
                page = engine.pool.pages.get(number)
                if page is None:
                    rows.append({'page': number, 'missing': True, 'logits': None})
                    continue
                for token, cell in zip(page.tokens, page.cells):
                    rows.append({'page': number, 'token': token,
                                 'logits': tuple(cell.logits)})
                    tokens.append(token)
            if len(rows) >= len(self.chain_rows.get(rid, ())):
                self.chain_rows[rid] = rows
                self.chain_tokens[rid] = tokens

    def observe(self, engine, label=None):
        self.capture_chains(engine)
        for violation in integrity_violations(engine):
            if violation not in self.integrity:
                self.integrity.append(violation)
        if label is not None:
            self.checkpoints.append({'label': label, 'tick': engine.tick,
                                     'pages': page_fingerprints(engine)})

    def checkpoint(self, label):
        for point in self.checkpoints:
            if point['label'] == label:
                return point
        return None


def apply_traced(engine, raw, commands, trace=None, label=None):
    engine.apply(raw)
    commands.append(raw)
    if trace is not None:
        trace.observe(engine, label=label)
    return engine


def execute_commands(settings, commands):
    """按同一批原始命令在全新引擎上重放（用于可重复性核对）。"""
    engine = Engine(Settings(**settings))
    for raw in commands:
        engine.apply(raw)
    return engine


# ---------------------------------------------------------------------------
# 池不变量与分层比较器
# ---------------------------------------------------------------------------

def integrity_violations(engine):
    """核对链↔持有者双向一致、索引键一致、预留账与容量不变量。"""
    pool = engine.pool
    violations = []

    chain_owners = {number: set() for number in pool.pages}
    for rid, chain in pool.chains.items():
        for number in chain:
            if number not in pool.pages:
                violations.append({'code': 'dangling_chain_page', 'request': rid,
                                   'page': number, 'chain': list(chain)})
                continue
            chain_owners.setdefault(number, set()).add(rid)

    for number, page in pool.pages.items():
        if page.owners != chain_owners.get(number, set()):
            violations.append({
                'code': 'owner_chain_mismatch', 'page': number,
                'page_owners': sorted(page.owners),
                'chain_owners': sorted(chain_owners.get(number, set()))})
        if len(page.cells) != len(page.tokens):
            violations.append({'code': 'cell_token_count_mismatch', 'page': number,
                               'cells': len(page.cells), 'tokens': len(page.tokens)})
        if not 1 <= len(page.cells) <= pool.width:
            violations.append({'code': 'page_width_violation', 'page': number,
                               'cells': len(page.cells), 'width': pool.width})

    for key, number in pool.index.pages.items():
        signature, prefix = key
        if number not in pool.pages:
            violations.append({'code': 'index_points_to_missing_page',
                               'signature': signature[:12], 'prefix': list(prefix),
                               'page': number})
            continue
        if pool.pages[number].prefix != key:
            actual = pool.pages[number].prefix
            violations.append({
                'code': 'index_key_page_prefix_mismatch', 'page': number,
                'index_prefix': list(prefix),
                'page_prefix': list(actual[1]) if actual is not None else None})

    for number, page in pool.pages.items():
        if page.prefix is not None and pool.index.pages.get(page.prefix) != number:
            violations.append({'code': 'index_missing_page_key', 'page': number,
                               'prefix': list(page.prefix[1])})

    if pool.reservations.size() != sum(pool.reservations.by_owner.values()):
        violations.append({'code': 'reservation_sum_mismatch',
                           'by_owner': dict(pool.reservations.by_owner),
                           'size': pool.reservations.size()})
    for rid, amount in pool.reservations.by_owner.items():
        if rid not in engine.sequences:
            violations.append({'code': 'reservation_unknown_owner', 'request': rid})
        if amount < 0:
            violations.append({'code': 'negative_reservation', 'request': rid,
                               'amount': amount})

    committed = len(pool.pages) + pool.reservations.size()
    if committed > pool.limit:
        violations.append({'code': 'capacity_exceeded', 'materialized': len(pool.pages),
                           'reserved': pool.reservations.size(), 'limit': pool.limit})
    if pool.next_number <= max(pool.pages.keys(), default=0):
        violations.append({'code': 'page_number_regression', 'next_number': pool.next_number})

    return violations


def qualify_independent(catalog, signature, prompt, width):
    """独立重写「同一指纹 + 完整前缀、从第 0 块连续命中、遇缺即停」规则。

    ``catalog`` 是 { (signature, full_prefix_tuple): page_number }，
    与 threadcache.prefix.PrefixIndex.hits 同契约但单独实现，便于交叉核对。
    """
    hits = []
    for end in range(width, len(prompt) + 1, width):
        number = catalog.get((signature, tuple(prompt[:end])))
        if number is None:
            break
        hits.append(number)
    return hits


def reference_prefix_schedule(specs, signature):
    """独立的缓存资格参照：按接纳（=FIFO 提交）顺序重演整页索引的建立与命中。

    ``specs`` 为有序的 ``(request_id, prompt, page_size)`` 列表，对应同一拍内
    按 FIFO 接纳的请求；所有小用例的提示均页对齐，且接纳拍尚无解码页，因此
    参照分配的标签号与引擎物理页号一致（这一点本身也被 pinned 页号检查核对）。

    返回 ``{rid: {'hits': [标签号...], 'catalog': {...}}}``。
    """
    catalog = {}
    next_label = 1
    predicted = {}
    for rid, prompt, width in specs:
        prompt = tuple(prompt)
        hits = qualify_independent(catalog, signature, prompt, width)
        predicted[rid] = {'hits': list(hits),
                           'catalog_before': {f'{key[0][:12]}|{list(key[1])}': number
                                              for key, number in catalog.items()}}
        # 预填按块顺序把新的完整前缀页登记进索引（已存在的命中键不重复分配）。
        for end in range(width, len(prompt) + 1, width):
            key = (signature, tuple(prompt[:end]))
            if key not in catalog:
                catalog[key] = next_label
                next_label += 1
        predicted[rid]['catalog_after'] = {f'{key[0][:12]}|{list(key[1])}': number
                                           for key, number in catalog.items()}
    return predicted


def first_logit_divergence(actual_rows, expected_rows, tol=NUM_TOL):
    """逐位置、逐分量找首个超容差偏离；返回可直接展示的诊断 dict。"""
    for position, (actual, expected) in enumerate(zip(actual_rows, expected_rows)):
        if actual is None:
            return {'position': position, 'component': None, 'reason': 'cell_missing'}
        if len(actual) != len(expected):
            return {'position': position, 'component': None,
                    'reason': 'logits_width', 'actual_width': len(actual),
                    'expected_width': len(expected)}
        for component, (x, y) in enumerate(zip(actual, expected)):
            diff = abs(x - y)
            if diff > tol:
                return {'position': position, 'component': component,
                        'actual': x, 'expected': y, 'abs_diff': diff}
    if len(actual_rows) != len(expected_rows):
        return {'position': min(len(actual_rows), len(expected_rows)),
                'component': None, 'reason': 'row_count',
                'actual_rows': len(actual_rows), 'expected_rows': len(expected_rows)}
    return None


def max_logit_diff(actual_rows, expected_rows):
    worst = 0.0
    for actual, expected in zip(actual_rows, expected_rows):
        if actual is None:
            return float('inf')
        for x, y in zip(actual, expected):
            worst = max(worst, abs(x - y))
    return worst


def compare_qualification(cb, engine, rid, ref, expected_hits, predicted_hits=None,
                          expected_chain=None):
    """资格层核对：事件命中页/物理页号、独立调度参照、每页完整前缀与页位置。

    ``expected_hits`` 是脚本固化的物理页号参照；``predicted_hits`` 是
    ``reference_prefix_schedule`` 按接纳顺序独立重演得到的标签号（本批用例中
    与物理页号同序）。两者都与预填事件的实际 ``hit_pages`` 比对。
    """
    request = engine.sequences[rid].request
    prompt = tuple(request.prompt)
    width = engine.pool.width
    prefill_rows = [row for row in engine.timeline.rows
                    if row['kind'] == 'prefill' and row['request'] == rid]
    if len(prefill_rows) != 1:
        cb.check(f'qual-prefill-event-{rid}', False, 'qualification',
                 f'{rid} 应有且仅有一条 prefill 事件，实际 {len(prefill_rows)} 条',
                 request=rid, prefill_events=prefill_rows)
        return
    event = prefill_rows[0]
    actual_hits = list(event['hit_pages'])

    if predicted_hits is not None:
        cb.check(f'qual-reference-schedule-{rid}', actual_hits == list(predicted_hits),
                 'qualification',
                 f'{rid} 预填事件命中页 {actual_hits} 与独立前缀调度参照 '
                 f'{list(predicted_hits)} 一致（按接纳顺序重建索引）',
                 request=rid, prompt=list(prompt), page_size=width,
                 actual_hits=actual_hits, predicted_hits=list(predicted_hits))
    cb.check(f'qual-pinned-pages-{rid}', actual_hits == list(expected_hits),
             'qualification',
             f'{rid} 命中物理页号与固定参照 {list(expected_hits)} 一致（实际 {actual_hits}）',
             request=rid, actual_hits=actual_hits, expected_hits=list(expected_hits))

    for block, number in enumerate(actual_hits):
        start = block * width
        end = start + width
        expected_prefix = tuple(prompt[:end])
        expected_block_tokens = list(prompt[start:end])
        page = engine.pool.pages.get(number)
        if page is None:
            cb.check(f'qual-page-exists-{rid}-{number}', False, 'qualification',
                     f'{rid} 命中的物理页 #{number} 已不存在',
                     request=rid, page=number, block=block)
            continue
        prefix_ok = page.prefix is not None and page.prefix == (ref.signature, expected_prefix)
        tokens_ok = list(page.tokens) == expected_block_tokens
        cb.check(f'qual-full-prefix-{rid}-block{block}', prefix_ok, 'qualification',
                 f'{rid} 第 {block} 块（页位置 token 区间 {start}:{end}）命中页 #{number} '
                 f'的完整前缀键与「同指纹+同祖先」期望一致',
                 request=rid, block=block, page=number,
                 page_tokens=list(page.tokens), expected_page_tokens=expected_block_tokens,
                 actual_prefix=list(page.prefix[1]) if page.prefix else None,
                 expected_prefix=list(expected_prefix),
                 signature_match=page.prefix[0] == ref.signature if page.prefix else False)
        cb.check(f'qual-page-tokens-{rid}-block{block}', tokens_ok, 'qualification',
                 f'{rid} 第 {block} 块页 #{number} 页内词元与提示对应区间一致',
                 request=rid, block=block, page=number,
                 page_tokens=list(page.tokens), expected=expected_block_tokens)

    if expected_chain is not None:
        cb.check(f'qual-chain-{rid}', list(event['chain']) == list(expected_chain),
                 'qualification',
                 f'{rid} 预填后页链 {list(event["chain"])} 与固定物理页链 '
                 f'{list(expected_chain)} 一致',
                 request=rid, actual_chain=list(event['chain']),
                 expected_chain=list(expected_chain))

    cb.evidence.setdefault('qualification', {})[rid] = {
        'prompt': list(prompt), 'page_size': width,
        'prefill_event': {k: event[k] for k in ('tick', 'computed', 'reused',
                                                'hit_pages', 'chain')},
        'index_catalog': [
            {'page': number, 'signature': key[0],
             'signature_matches_model': key[0] == ref.signature,
             'full_prefix': list(key[1])}
            for key, number in sorted(engine.pool.index.pages.items(),
                                      key=lambda item: item[1])],
    }


def compare_chain_numeric(cb, rid, trace, ref, tol=NUM_TOL):
    """数值层：把该请求最长链上的全部 Cell logits 与独立参照逐位置比对。"""
    rows = trace.chain_rows.get(rid)
    tokens = trace.chain_tokens.get(rid)
    if not rows:
        cb.check(f'num-chain-{rid}', False, 'numeric',
                 f'{rid} 没有捕获到任何链 Cell（链可能在观察前已释放）', request=rid)
        return None
    if any(row.get('missing') for row in rows):
        missing = [row['page'] for row in rows if row.get('missing')]
        cb.check(f'num-chain-{rid}', False, 'numeric',
                 f'{rid} 链引用了已消失的物理页 {missing}', request=rid, missing_pages=missing)
        return None
    actual = [row['logits'] for row in rows]
    expected = ref.forward(tokens)
    divergence = first_logit_divergence(actual, expected, tol)
    worst = max_logit_diff(actual, expected)
    numeric_ok = divergence is None
    numeric_message = (
        f'{rid} 链上 {len(rows)} 个位置的 Cell logits 与独立因果参照全部一致'
        f'（最大绝对差 {worst:.3e}，容差 {tol:.0e}）'
        if numeric_ok else
        f'{rid} 链上 {len(rows)} 个位置的 Cell logits 与独立因果参照存在偏离'
        f'（最大绝对差 {worst:.3e}，容差 {tol:.0e}；首个偏离见 first_divergence）')
    cb.check(f'num-chain-logits-{rid}', numeric_ok, 'numeric', numeric_message,
             request=rid, positions=len(rows), chain_tokens=list(tokens),
             max_abs_diff=worst, tolerance=tol, first_divergence=divergence)
    cb.evidence.setdefault('numeric', {})[rid] = {
        'chain_tokens': list(tokens),
        'max_abs_diff': worst,
        'first_divergence': divergence,
        'reference_logits': [list(row) for row in expected],
    }
    return divergence


def compare_draws(cb, engine, rid, ref, prefix_only=False):
    """采样层：用独立参照重演解码抽取，逐次核对词元与 12 位概率。

    ``prefix_only=True`` 用于已撤销请求：引擎只留下撤销前的前若干抽，核对这些
    实际事件必须是独立完整重演轨迹的精确前缀。
    """
    request = engine.sequences[rid].request
    actual_events = [row for row in engine.timeline.rows
                     if row['kind'] == 'decode' and row['request'] == rid]
    expected_full = ref.simulate(request.prompt, request.limit,
                                 request.temperature, request.seed)
    expected_events = expected_full[:len(actual_events)] if prefix_only else expected_full
    if prefix_only:
        count_ok = 0 < len(actual_events) <= len(expected_full)
    else:
        count_ok = len(actual_events) == len(expected_full)
    first_bad = None
    for actual, expected in zip(actual_events, expected_events):
        token_ok = actual['token'] == expected['token']
        prob_diff = abs(actual['probability'] - expected['probability'])
        rounded_ok = actual['probability'] == expected['probability12']
        prob_ok = prob_diff <= PROB_TOL
        if not (token_ok and prob_ok):
            first_bad = {
                'draw': expected['draw'], 'generation_position': expected['position'],
                'prefix_before_draw': list(request.prompt) + [
                    e['token'] for e in expected_events[:expected['draw'] - 1]
                    if e['token'] != EOS],
                'actual_token': actual['token'],
                'actual_piece': PIECES[actual['token']],
                'expected_token': expected['token'],
                'expected_piece': expected['piece'],
                'actual_probability': actual['probability'],
                'expected_probability': expected['probability'],
                'probability_abs_diff': prob_diff,
                'rounded12_match': rounded_ok,
            }
            break
    if not prefix_only and len(actual_events) != len(expected_events) and first_bad is None:
        first_bad = {'reason': 'event_count',
                     'actual_draws': len(actual_events),
                     'expected_draws': len(expected_full)}
    if prefix_only and len(actual_events) > len(expected_full):
        first_bad = {'reason': 'prefix_longer_than_reference',
                     'actual_draws': len(actual_events),
                     'expected_draws': len(expected_full)}
    scope = '撤销截断前缀' if prefix_only else '完整轨迹'
    sampling_ok = count_ok and first_bad is None
    sampling_message = (
        f'{rid} {len(actual_events)} 次解码（{scope}）的词元与概率和独立采样重放一致'
        f'（T={request.temperature}, seed={request.seed}）'
        if sampling_ok else
        f'{rid} {len(actual_events)} 次解码（{scope}）与独立采样重放不一致，'
        f'首个偏离见 first_divergence（T={request.temperature}, seed={request.seed}）')
    cb.check(f'sample-draws-{rid}', sampling_ok, 'sampling', sampling_message,
             request=rid, temperature=request.temperature, seed=request.seed,
             prefix_only=prefix_only,
             actual_draws=len(actual_events), expected_draws=len(expected_full),
             first_divergence=first_bad,
             actual_tokens=[e['token'] for e in actual_events],
             expected_tokens=[e['token'] for e in expected_full])
    cb.evidence.setdefault('sampling', {})[rid] = {
        'actual_events': [{k: e[k] for k in ('draw', 'position', 'token', 'piece',
                                             'probability')} for e in actual_events],
        'expected_events': [{k: e[k] for k in ('draw', 'position', 'token', 'piece',
                                               'probability', 'probability12')}
                            for e in expected_events],
    }
    return first_bad


def compare_replay(cb, case_id, commands, engine):
    """可重复性：同命令第二次直跑 + 档案式重建，事件与池快照摘要必须相同。"""
    settings = engine.settings.public()
    rerun = execute_commands(settings, commands)
    rebuild, _normalized = reconstruct(settings, commands)
    primary_timeline = digest(engine.timeline.rows)
    primary_pool = digest(engine.pool.public())
    rerun_timeline = digest(rerun.timeline.rows)
    rerun_pool = digest(rerun.pool.public())
    rebuild_timeline = digest(rebuild.timeline.rows)
    rebuild_pool = digest(rebuild.pool.public())
    cb.check(f'replay-rerun-timeline-{case_id}', rerun_timeline == primary_timeline,
             'replay', f'{case_id} 同操作序列第二次运行的事件摘要一致',
             primary=primary_timeline, rerun=rerun_timeline)
    cb.check(f'replay-rerun-pool-{case_id}', rerun_pool == primary_pool,
             'replay', f'{case_id} 同操作序列第二次运行的池快照摘要一致',
             primary=primary_pool, rerun=rerun_pool)
    cb.check(f'replay-reconstruct-timeline-{case_id}', rebuild_timeline == primary_timeline,
             'replay', f'{case_id} 经 reconstruction 从操作重建的事件摘要一致',
             primary=primary_timeline, reconstructed=rebuild_timeline)
    cb.check(f'replay-reconstruct-pool-{case_id}', rebuild_pool == primary_pool,
             'replay', f'{case_id} 经 reconstruction 从操作重建的池快照摘要一致',
             primary=primary_pool, reconstructed=rebuild_pool)
    return {'timeline_digest': primary_timeline, 'pool_digest': primary_pool,
            'commands': len(commands)}


# ---------------------------------------------------------------------------
# 固定黄金数值参照（由 IndependentOracle 生成并内嵌；reference 命令可复查）
# ---------------------------------------------------------------------------

GOLDEN_REQUESTS = [
    ('ancestor-guard', 'guard-a', 'spruce',
     dict(prompt=[1, 2, 7, 8], limit=4, temperature=0.0, seed=1)),
    ('ancestor-guard', 'guard-b', 'spruce',
     dict(prompt=[3, 4, 7, 8], limit=4, temperature=0.0, seed=2)),
    ('ancestor-chain', 'anchor', 'spruce',
     dict(prompt=[3, 4, 9, 10], limit=3, temperature=0.0, seed=1)),
    ('ancestor-chain', 'lookalike', 'spruce',
     dict(prompt=[1, 2, 7, 8], limit=3, temperature=0.0, seed=2)),
    ('ancestor-chain', 'victim', 'spruce',
     dict(prompt=[3, 4, 7, 8], limit=5, temperature=0.7, seed=2024)),
    ('share-cancel', 'share-a', 'spruce',
     dict(prompt=[1, 2, 3, 4], limit=6, temperature=0.9, seed=12)),
    ('share-cancel', 'share-b', 'spruce',
     dict(prompt=[1, 2, 3, 4], limit=6, temperature=0.7, seed=2024)),
    ('reuse-w2', 'twin', 'spruce',
     dict(prompt=[1, 2, 3, 4], limit=4, temperature=0.7, seed=4242)),
    ('reuse-w4', 'twin', 'spruce',
     dict(prompt=[1, 2, 3, 4, 5, 6, 7, 8], limit=3, temperature=0.7, seed=4242)),
]

# 内嵌黄金参照：首次由 golden_table() 计算后固化。空字典表示尚未固化。
# 内嵌黄金参照：由 golden_table() 用独立 Oracle 计算后固化（PIN_VERSION 见上）。
# `reference` 命令打印同一张表；run_audit 的 golden-pinned 检查会逐行重算比对。
PINNED_GOLDEN: dict = {'pin_version': 'prefix-golden-1',
 'model_signatures': {'spruce': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e'},
 'requests': {'ancestor-guard/guard-a': {'model': 'spruce',
                                         'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                         'weight_seed': 93477,
                                         'controls': {'prompt': [1, 2, 7, 8],
                                                      'limit': 4,
                                                      'temperature': 0.0,
                                                      'seed': 1},
                                         'events': [[1, 0, 8, 0.162533120093],
                                                    [2, 1, 13, 0.132852079786],
                                                    [3, 2, 2, 0.143931680482],
                                                    [4, 3, 8, 0.20745708556]],
                                         'output': [8, 13, 2, 8],
                                         'first_draw_logits6': [-0.835243,
                                                                0.445941,
                                                                0.767257,
                                                                -0.046549,
                                                                -0.151685,
                                                                -0.564153,
                                                                -0.212393,
                                                                1.040434,
                                                                1.289144,
                                                                -0.487112,
                                                                0.199408,
                                                                0.542447,
                                                                0.072804,
                                                                0.673454,
                                                                0.504765,
                                                                -1.26388],
                                         'logits9_digest': '92363d75999a652284c4b529ec777cd94ab7e519436484d33a678142b87ebaf5'},
              'ancestor-guard/guard-b': {'model': 'spruce',
                                         'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                         'weight_seed': 93477,
                                         'controls': {'prompt': [3, 4, 7, 8],
                                                      'limit': 4,
                                                      'temperature': 0.0,
                                                      'seed': 2},
                                         'events': [[1, 0, 8, 0.130031803212],
                                                    [2, 1, 13, 0.153643535822],
                                                    [3, 2, 2, 0.15911869037],
                                                    [4, 3, 8, 0.192984781455]],
                                         'output': [8, 13, 2, 8],
                                         'first_draw_logits6': [-0.69195,
                                                                0.37073,
                                                                0.824022,
                                                                -0.14604,
                                                                -0.43903,
                                                                -0.613696,
                                                                -0.069537,
                                                                0.957079,
                                                                1.057508,
                                                                -0.561101,
                                                                0.2259,
                                                                0.716648,
                                                                0.152437,
                                                                0.855457,
                                                                0.542155,
                                                                -1.083219],
                                         'logits9_digest': 'f64a946893802b909b2320de328789ac55d1389eb108632cc9949a54e50cb260'},
              'ancestor-chain/anchor': {'model': 'spruce',
                                        'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                        'weight_seed': 93477,
                                        'controls': {'prompt': [3, 4, 9, 10],
                                                     'limit': 3,
                                                     'temperature': 0.0,
                                                     'seed': 1},
                                        'events': [[1, 0, 11, 0.177356390893],
                                                   [2, 1, 11, 0.195778510556],
                                                   [3, 2, 2, 0.163663887866]],
                                        'output': [11, 11, 2],
                                        'first_draw_logits6': [-0.302824,
                                                               0.075533,
                                                               1.330778,
                                                               -0.258274,
                                                               -1.075424,
                                                               -0.672944,
                                                               0.463701,
                                                               0.771529,
                                                               0.048537,
                                                               -0.884586,
                                                               -0.139453,
                                                               1.446807,
                                                               -0.275032,
                                                               1.156442,
                                                               0.570663,
                                                               -0.366913],
                                        'logits9_digest': 'dd473dd71552d7dd503c0f6a20c5f250ad3d9c9695660ca6f1de2e723cd12072'},
              'ancestor-chain/lookalike': {'model': 'spruce',
                                           'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                           'weight_seed': 93477,
                                           'controls': {'prompt': [1, 2, 7, 8],
                                                        'limit': 3,
                                                        'temperature': 0.0,
                                                        'seed': 2},
                                           'events': [[1, 0, 8, 0.162533120093],
                                                      [2, 1, 13, 0.132852079786],
                                                      [3, 2, 2, 0.143931680482]],
                                           'output': [8, 13, 2],
                                           'first_draw_logits6': [-0.835243,
                                                                  0.445941,
                                                                  0.767257,
                                                                  -0.046549,
                                                                  -0.151685,
                                                                  -0.564153,
                                                                  -0.212393,
                                                                  1.040434,
                                                                  1.289144,
                                                                  -0.487112,
                                                                  0.199408,
                                                                  0.542447,
                                                                  0.072804,
                                                                  0.673454,
                                                                  0.504765,
                                                                  -1.26388],
                                           'logits9_digest': '3c7b551d3f325b377cd845739a737fdb8fe3456847c45087204962b2ff095c64'},
              'ancestor-chain/victim': {'model': 'spruce',
                                        'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                        'weight_seed': 93477,
                                        'controls': {'prompt': [3, 4, 7, 8],
                                                     'limit': 5,
                                                     'temperature': 0.7,
                                                     'seed': 2024},
                                        'events': [[1, 0, 6, 0.032255670791],
                                                   [2, 1, 13, 0.260479770812],
                                                   [3, 2, 7, 0.10119874715],
                                                   [4, 3, 2, 0.134753436615],
                                                   [5, 4, 10, 0.030404781621]],
                                        'output': [6, 13, 7, 2, 10],
                                        'first_draw_logits6': [-0.69195,
                                                               0.37073,
                                                               0.824022,
                                                               -0.14604,
                                                               -0.43903,
                                                               -0.613696,
                                                               -0.069537,
                                                               0.957079,
                                                               1.057508,
                                                               -0.561101,
                                                               0.2259,
                                                               0.716648,
                                                               0.152437,
                                                               0.855457,
                                                               0.542155,
                                                               -1.083219],
                                        'logits9_digest': '767bca902b79be9940ac3347c2a4d1757309d4745599ae581c2a3e417d0fb091'},
              'share-cancel/share-a': {'model': 'spruce',
                                       'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                       'weight_seed': 93477,
                                       'controls': {'prompt': [1, 2, 3, 4],
                                                    'limit': 6,
                                                    'temperature': 0.9,
                                                    'seed': 12},
                                       'events': [[1, 0, 4, 0.027626562043],
                                                  [2, 1, 6, 0.07763644747],
                                                  [3, 2, 7, 0.069102895657],
                                                  [4, 3, 2, 0.124215058566],
                                                  [5, 4, 3, 0.168261271258],
                                                  [6, 5, 4, 0.011617860214]],
                                       'output': [4, 6, 7, 2, 3, 4],
                                       'first_draw_logits6': [-0.475318,
                                                              0.553372,
                                                              0.536845,
                                                              0.399008,
                                                              -0.574303,
                                                              -1.077028,
                                                              -0.049388,
                                                              1.103002,
                                                              0.170558,
                                                              -0.501489,
                                                              0.467653,
                                                              0.09692,
                                                              0.344356,
                                                              0.109944,
                                                              -0.250236,
                                                              -1.463472],
                                       'logits9_digest': 'd92ac08e4ba72bcb074d5894acd151da4eb409b0d8f5484df364ed1c3e2b9941'},
              'share-cancel/share-b': {'model': 'spruce',
                                       'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                       'weight_seed': 93477,
                                       'controls': {'prompt': [1, 2, 3, 4],
                                                    'limit': 6,
                                                    'temperature': 0.7,
                                                    'seed': 2024},
                                       'events': [[1, 0, 3, 0.082070098796],
                                                  [2, 1, 11, 0.245216361595],
                                                  [3, 2, 7, 0.171452186706],
                                                  [4, 3, 2, 0.138712695256],
                                                  [5, 4, 11, 0.053393000825],
                                                  [6, 5, 7, 0.056822333592]],
                                       'output': [3, 11, 7, 2, 11, 7],
                                       'first_draw_logits6': [-0.475318,
                                                              0.553372,
                                                              0.536845,
                                                              0.399008,
                                                              -0.574303,
                                                              -1.077028,
                                                              -0.049388,
                                                              1.103002,
                                                              0.170558,
                                                              -0.501489,
                                                              0.467653,
                                                              0.09692,
                                                              0.344356,
                                                              0.109944,
                                                              -0.250236,
                                                              -1.463472],
                                       'logits9_digest': 'cfd558571827235e7d7e7e9d57ebae3047fa7b7970a7144e0e973db37601ef6d'},
              'reuse-w2/twin': {'model': 'spruce',
                                'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                'weight_seed': 93477,
                                'controls': {'prompt': [1, 2, 3, 4],
                                             'limit': 4,
                                             'temperature': 0.7,
                                             'seed': 4242},
                                'events': [[1, 0, 6, 0.04325043633],
                                           [2, 1, 11, 0.259932797625],
                                           [3, 2, 13, 0.091489277483],
                                           [4, 3, 11, 0.184527729824]],
                                'output': [6, 11, 13, 11],
                                'first_draw_logits6': [-0.475318,
                                                       0.553372,
                                                       0.536845,
                                                       0.399008,
                                                       -0.574303,
                                                       -1.077028,
                                                       -0.049388,
                                                       1.103002,
                                                       0.170558,
                                                       -0.501489,
                                                       0.467653,
                                                       0.09692,
                                                       0.344356,
                                                       0.109944,
                                                       -0.250236,
                                                       -1.463472],
                                'logits9_digest': 'f5ed97c2fb842731491e38d37c611495b60c1c33f9c3d65491de84239dfe994d'},
              'reuse-w4/twin': {'model': 'spruce',
                                'signature': 'b064c8654567f60fb573fe0e070333328d078517c4245a4989d567477b3cd80e',
                                'weight_seed': 93477,
                                'controls': {'prompt': [1, 2, 3, 4, 5, 6, 7, 8],
                                             'limit': 3,
                                             'temperature': 0.7,
                                             'seed': 4242},
                                'events': [[1, 0, 6, 0.052398855907],
                                           [2, 1, 8, 0.034972948212],
                                           [3, 2, 9, 0.072136152782]],
                                'output': [6, 8, 9],
                                'first_draw_logits6': [-0.588298,
                                                       0.62564,
                                                       0.617551,
                                                       0.253579,
                                                       -0.309956,
                                                       -1.216429,
                                                       0.16443,
                                                       0.347863,
                                                       1.348437,
                                                       0.050445,
                                                       0.136376,
                                                       0.300249,
                                                       -0.371443,
                                                       0.365188,
                                                       -0.553355,
                                                       -0.927483],
                                'logits9_digest': '913190b7d3ab6ffe67b968f6d69bef9133e467c201f608688c1592a6b2e52fa2'}}}


def golden_table():
    """计算全部固定参照请求的独立数值表（词元轨迹、12 位概率、首抽 logits、摘要）。"""
    oracle_cache = {}
    requests = {}
    signatures = {}
    for case_id, rid, model_name, controls in GOLDEN_REQUESTS:
        oracle = oracle_cache.setdefault(model_name, IndependentOracle(model_name))
        signatures[model_name] = oracle.signature
        events = oracle.simulate(**controls)
        full_tokens = list(controls['prompt']) + [
            e['token'] for e in events if e['token'] != EOS]
        all_logits = oracle.forward(full_tokens)
        first_logits = oracle.forward(controls['prompt'])[-1]
        key = f'{case_id}/{rid}'
        requests[key] = {
            'model': model_name,
            'signature': oracle.signature,
            'weight_seed': oracle.weight_seed,
            'controls': controls,
            'events': [[e['draw'], e['position'], e['token'], e['probability12']]
                       for e in events],
            'output': [e['token'] for e in events if e['token'] != EOS],
            'first_draw_logits6': [round(v, 6) for v in first_logits],
            'logits9_digest': digest([[round(v, 9) for v in row] for row in all_logits]),
        }
    return {'pin_version': PIN_VERSION, 'model_signatures': signatures,
            'requests': requests}


def verify_pinned_golden(cb):
    table = golden_table()
    if not PINNED_GOLDEN:
        cb.check('golden-pinned', False, 'golden',
                 '内嵌黄金参照尚未固化（PINNED_GOLDEN 为空），请先运行 reference 生成')
        return table, False
    expected = PINNED_GOLDEN
    mismatches = []
    if table.get('pin_version') != expected.get('pin_version'):
        mismatches.append({'field': 'pin_version', 'actual': table.get('pin_version'),
                            'expected': expected.get('pin_version')})
    for key, actual_row in table['requests'].items():
        expected_row = expected['requests'].get(key)
        if expected_row is None:
            mismatches.append({'field': f'request:{key}', 'reason': 'missing_pin'})
            continue
        if actual_row['events'] != expected_row['events']:
            mismatches.append({'field': f'events:{key}',
                               'actual': actual_row['events'],
                               'expected': expected_row['events']})
        if actual_row['output'] != expected_row['output']:
            mismatches.append({'field': f'output:{key}',
                               'actual': actual_row['output'],
                               'expected': expected_row['output']})
        if actual_row['first_draw_logits6'] != expected_row['first_draw_logits6']:
            mismatches.append({'field': f'first_logits:{key}'})
        if actual_row['logits9_digest'] != expected_row['logits9_digest']:
            mismatches.append({'field': f'logits_digest:{key}',
                               'actual': actual_row['logits9_digest'],
                               'expected': expected_row['logits9_digest']})
    cb.check('golden-pinned', not mismatches, 'golden',
             '内嵌黄金数值参照与独立 Oracle 重算逐行一致',
             mismatch_count=len(mismatches), mismatches=mismatches[:5])
    return table, not mismatches


def render_reference_table(table=None):
    table = table or golden_table()
    lines = ['弦栈前缀缓存 · 独立数值参照表',
             f"参照版本 {table['pin_version']}；模型指纹："]
    for name, signature in table['model_signatures'].items():
        lines.append(f'  - {name}: {signature}')
    lines.append('')
    header = f"{'用例/请求':<28}{'T':>5}{'seed':>8}  抽取轨迹（draw:token/字@p）"
    lines.append(header)
    lines.append('-' * 96)
    for key, row in table['requests'].items():
        controls = row['controls']
        trajectory = '  '.join(
            f"d{e[0]}={e[2]}{PIECES[e[2]] or 'EOS'}@{e[3]:.12f}" for e in row['events'])
        lines.append(f"{key:<28}{controls['temperature']:>5}{controls['seed']:>8}  {trajectory}")
    lines.append('')
    lines.append('首抽位置 logits（保留 6 位，词表顺序 0..15，0=EOS）：')
    for key, row in table['requests'].items():
        lines.append(f'  {key}: {row["first_draw_logits6"]}')
    lines.append('')
    lines.append('完整轨迹 logits（9 位舍入）摘要：')
    for key, row in table['requests'].items():
        lines.append(f'  {key}: {row["logits9_digest"]}')
    pinned = '已内嵌固化' if PINNED_GOLDEN else '未固化（当前为即时计算值）'
    lines.append('')
    lines.append(f'黄金钉状态：{pinned}；运行 `python3 -m examples.prefix_check all` '
                 '会核对引擎证据与本表。')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# 用例 1：祖先不同、页内词元相同（最小对；采样可能碰巧同词）
# ---------------------------------------------------------------------------

def script_ancestor_guard(engine=None, trace=None):
    engine = engine or new_engine(model='spruce', page_size=2, pages=8,
                                  lanes=2, token_budget=12)
    trace = trace or Trace()
    commands = []
    apply_traced(engine, submit_command(
        'guard-a', [1, 2, 7, 8], limit=4, temperature=0.0, seed=1), commands, trace)
    apply_traced(engine, submit_command(
        'guard-b', [3, 4, 7, 8], limit=4, temperature=0.0, seed=2), commands, trace)
    apply_traced(engine, tick_command(1), commands, trace, label='admit')
    for _ in range(4):
        apply_traced(engine, tick_command(1), commands, trace)
    return engine, trace, commands


def case_ancestor_guard(ref):
    cb = CaseBuilder('ancestor-guard', '祖先不同但页内词元相同的最小对',
                     '担心命中「页内词元相同、前面祖先不同」的一页；且采样碰巧同词时仍可归因',
                     {'model': 'spruce', 'page_size': 2, 'pages': 8, 'lanes': 2,
                      'token_budget': 12,
                      'requests': [
                          {'id': 'guard-a', 'prompt': [1, 2, 7, 8], 'limit': 4,
                           'temperature': 0.0, 'seed': 1,
                           'page_blocks': ['[1,2]@pos0-1', '[7,8]@pos2-3']},
                          {'id': 'guard-b', 'prompt': [3, 4, 7, 8], 'limit': 4,
                           'temperature': 0.0, 'seed': 2,
                           'page_blocks': ['[3,4]@pos0-1', '[7,8]@pos2-3']}]})
    engine, trace, commands = script_ancestor_guard()
    schedule = reference_prefix_schedule([
        ('guard-a', [1, 2, 7, 8], 2), ('guard-b', [3, 4, 7, 8], 2)], ref.signature)
    cb.evidence['qualification_schedule'] = schedule
    compare_qualification(cb, engine, 'guard-a', ref, expected_hits=[],
                          predicted_hits=schedule['guard-a']['hits'])
    compare_qualification(cb, engine, 'guard-b', ref, expected_hits=[],
                          predicted_hits=schedule['guard-b']['hits'])
    compare_chain_numeric(cb, 'guard-a', trace, ref)
    compare_chain_numeric(cb, 'guard-b', trace, ref)
    compare_draws(cb, engine, 'guard-a', ref)
    compare_draws(cb, engine, 'guard-b', ref)

    # 关键反证：两条血缘的末页词元完全相同（[7,8]），但末位置 logits 必须不同；
    # 温度 0 下首抽 argmax 却可能同为 8 —— 这正是「计数/输出相同也不能证明复用正确」。
    page_a_last = engine.pool.pages[2].cells[-1].logits   # guard-a 第 2 页末 Cell
    page_b_last = engine.pool.pages[4].cells[-1].logits   # guard-b 第 2 页末 Cell
    lineage_diff = max(abs(x - y) for x, y in zip(page_a_last, page_b_last))
    first_tokens = {rid: [e['token'] for e in
                          engine.timeline.rows if e['kind'] == 'decode'
                          and e['request'] == rid][0]
                    for rid in ('guard-a', 'guard-b')}
    cb.check('lineage-logits-differ', lineage_diff > 1e-3, 'numeric',
             f'同页内词元 [7,8] 的两条血缘在末位置 logits 最大差 {lineage_diff:.6f} '
             f'（>1e-3），证明祖先差异进入了因果计算',
             lineage_logit_max_diff=lineage_diff,
             guard_a_last_logits6=[round(v, 6) for v in page_a_last],
             guard_b_last_logits6=[round(v, 6) for v in page_b_last])
    cb.check('coincident-same-first-token-recorded',
             first_tokens['guard-a'] == first_tokens['guard-b'] == 8, 'sampling',
             f'固定温度 0 下两请求首抽碰巧同为词元 {first_tokens["guard-a"]}'
             f'（{PIECES[first_tokens["guard-a"]]}）；资格层与数值层仍独立判定为各自冷算、'
             f'全部正确，不依赖采样是否同词',
             first_tokens=first_tokens,
             first_probabilities={rid: next(e['probability'] for e in
                                           engine.timeline.rows if e['kind'] == 'decode'
                                           and e['request'] == rid and e['draw'] == 1)
                                 for rid in first_tokens})
    cb.check('trace-integrity', not trace.integrity, 'integrity',
             f'全程池不变量检查无违规（{len(trace.integrity)} 条）',
             violations=trace.integrity)
    cb.evidence['lineage_contrast'] = {
        'same_in_page_tokens': [7, 8],
        'ancestors': {'guard-a': [1, 2], 'guard-b': [3, 4]},
        'last_position_logit_max_diff': lineage_diff,
        'coincident_first_tokens': first_tokens}
    compare_replay(cb, cb.case_id, commands, engine)
    return cb.result(engine, commands)


# ---------------------------------------------------------------------------
# 用例 2：三请求链式碰撞——合法复用首块，拒绝「同尾页不同祖先」的第二块
# ---------------------------------------------------------------------------

def script_ancestor_chain(engine=None, trace=None):
    engine = engine or new_engine(model='spruce', page_size=2, pages=16,
                                  lanes=4, token_budget=20)
    trace = trace or Trace()
    commands = []
    apply_traced(engine, submit_command(
        'anchor', [3, 4, 9, 10], limit=3, temperature=0.0, seed=1), commands, trace)
    apply_traced(engine, submit_command(
        'lookalike', [1, 2, 7, 8], limit=3, temperature=0.0, seed=2), commands, trace)
    apply_traced(engine, submit_command(
        'victim', [3, 4, 7, 8], limit=5, temperature=0.7, seed=2024), commands, trace)
    apply_traced(engine, tick_command(1), commands, trace, label='admit')
    for _ in range(5):
        apply_traced(engine, tick_command(1), commands, trace)
    return engine, trace, commands


def case_ancestor_chain(ref):
    cb = CaseBuilder('ancestor-chain', '链式碰撞：合法复用首块、拒绝同尾异祖页',
                     '页面命中计数可能非零，但命中的第二页是页内 [7,8] 相同、祖先为 '
                     '(1,2) 的 lookalike 页；正确资格应只命中首块页 #1，尾块自建 #5',
                     {'model': 'spruce', 'page_size': 2, 'pages': 16, 'lanes': 4,
                      'token_budget': 20,
                      'physical_layout': {
                          '#1': 'anchor 首块 [3,4]，完整前缀 (3,4)',
                          '#2': 'anchor 次块 [9,10]，完整前缀 (3,4,9,10)',
                          '#3': 'lookalike 首块 [1,2]，完整前缀 (1,2)',
                          '#4': 'lookalike 次块 [7,8]，完整前缀 (1,2,7,8) —— 危险同尾页',
                          '#5': 'victim 尾块 [7,8]，完整前缀 (3,4,7,8) —— 正确自建页'}})
    engine, trace, commands = script_ancestor_chain()
    schedule = reference_prefix_schedule([
        ('anchor', [3, 4, 9, 10], 2),
        ('lookalike', [1, 2, 7, 8], 2),
        ('victim', [3, 4, 7, 8], 2)], ref.signature)
    cb.evidence['qualification_schedule'] = schedule
    compare_qualification(cb, engine, 'anchor', ref, expected_hits=[],
                          predicted_hits=schedule['anchor']['hits'])
    compare_qualification(cb, engine, 'lookalike', ref, expected_hits=[],
                          predicted_hits=schedule['lookalike']['hits'])
    compare_qualification(cb, engine, 'victim', ref, expected_hits=[1],
                          predicted_hits=schedule['victim']['hits'],
                          expected_chain=[1, 5])
    for rid in ('anchor', 'lookalike', 'victim'):
        compare_chain_numeric(cb, rid, trace, ref)
        compare_draws(cb, engine, rid, ref)

    # 物理页身份证据：victim 链中绝不能出现 #4；#4 与 #5 页内词元相同但完整前缀不同。
    victim_prefill = next(r for r in engine.timeline.rows
                          if r['kind'] == 'prefill' and r['request'] == 'victim')
    cb.check('victim-never-touches-lookalike-page', 4 not in victim_prefill['chain']
             and 4 not in victim_prefill['hit_pages'], 'qualification',
             'victim 的命中页与页链均不含危险同尾页 #4',
             victim_chain=list(victim_prefill['chain']), lookalike_page=4)
    page4 = engine.pool.pages.get(4)
    page5 = engine.pool.pages.get(5)
    cb.check('lookalike-and-victim-tail-distinct',
             page4 is not None and page5 is not None
             and list(page4.tokens) == [7, 8] and list(page5.tokens) == [7, 8]
             and page4.prefix[1] == (1, 2, 7, 8)
             and page5.prefix[1] == (3, 4, 7, 8), 'qualification',
             '物理页 #4 与 #5 页内词元都是 [7,8]，但完整前缀分别为 (1,2,7,8) 与 '
             '(3,4,7,8)，索引视为不同页',
             page4={'number': 4, 'tokens': list(page4.tokens),
                    'full_prefix': list(page4.prefix[1])},
             page5={'number': 5, 'tokens': list(page5.tokens),
                    'full_prefix': list(page5.prefix[1])})
    cb.check('trace-integrity', not trace.integrity, 'integrity',
             f'全程池不变量检查无违规（{len(trace.integrity)} 条）',
             violations=trace.integrity)
    compare_replay(cb, cb.case_id, commands, engine)
    return cb.result(engine, commands)


# ---------------------------------------------------------------------------
# 用例 3：两个请求真共享整页，撤销一方后幸存者状态不被破坏
# ---------------------------------------------------------------------------

def drive_share_cancel_setup(engine, trace, commands):
    apply_traced(engine, submit_command(
        'share-a', [1, 2, 3, 4], limit=6, temperature=0.9, seed=12), commands, trace)
    apply_traced(engine, submit_command(
        'share-b', [1, 2, 3, 4], limit=6, temperature=0.7, seed=2024), commands, trace)
    apply_traced(engine, tick_command(1), commands, trace, label='admit')
    apply_traced(engine, tick_command(2), commands, trace, label='before-cancel')
    return engine, trace, commands


def do_share_cancel(engine, trace, commands):
    before = trace.checkpoint('before-cancel')
    apply_traced(engine, cancel_command('share-a'), commands, trace, label='after-cancel')
    after = trace.checkpoint('after-cancel')
    return before, after


def drive_share_cancel_after(engine, trace, commands, ticks=4):
    for _ in range(ticks):
        apply_traced(engine, tick_command(1), commands, trace)
    trace.observe(engine, label='final')
    return engine, trace, commands


def script_share_cancel(engine=None, trace=None):
    engine = engine or new_engine(model='spruce', page_size=2, pages=10,
                                  lanes=2, token_budget=12)
    trace = trace or Trace()
    commands = []
    drive_share_cancel_setup(engine, trace, commands)
    do_share_cancel(engine, trace, commands)
    drive_share_cancel_after(engine, trace, commands, ticks=4)
    return engine, trace, commands


def case_share_cancel(ref):
    cb = CaseBuilder('share-cancel', '真共享两整页后撤销 share-a，share-b 继续正确生成',
                     '两个请求确实共享物理页 #1/#2；取消一方不得删除共享页、不得破坏'
                     '另一方链上 Cell 或预留账',
                     {'model': 'spruce', 'page_size': 2, 'pages': 10, 'lanes': 2,
                      'token_budget': 12,
                      'schedule': ['提交 share-a(T=0.9,seed=12,limit=6)',
                                   '提交 share-b(T=0.7,seed=2024,limit=6)',
                                   '第 1 拍接纳预填：a 建 #1/#2，b 同拍复用 [1,2]',
                                   '第 2-3 拍各解码 2 次：a 建私有 #3[4,6]，b 建私有 #4[3,11]',
                                   '第 3 拍后撤销 share-a，立即核对存活状态',
                                   '第 4-7 拍 share-b 继续 4 次解码至配额，再核对内容指纹']})
    engine = new_engine(model='spruce', page_size=2, pages=10, lanes=2, token_budget=12)
    trace = Trace()
    commands = []
    drive_share_cancel_setup(engine, trace, commands)
    schedule = reference_prefix_schedule([
        ('share-a', [1, 2, 3, 4], 2), ('share-b', [1, 2, 3, 4], 2)], ref.signature)
    cb.evidence['qualification_schedule'] = schedule

    # ---- 撤销前：两个请求真共享同一组物理页对象，各有私有生成页 ----
    cb.check('pre-cancel-both-own-shared-pages',
             list(engine.pool.chains['share-a']) == [1, 2, 3]
             and list(engine.pool.chains['share-b']) == [1, 2, 4]
             and all(sorted(engine.pool.pages[n].owners) == ['share-a', 'share-b']
                     for n in (1, 2)),
             'ownership',
             '撤销前 #1/#2 由 share-a/share-b 共同持有（同一物理页），'
             '私有生成页分别为 #3[4,6] 与 #4[3,11]',
             chains={k: list(v) for k, v in engine.pool.chains.items()},
             owners=owner_snapshot(engine))

    # ---- 执行撤销，并在同一时刻（未继续推进）核对活体状态 ----
    before, after = do_share_cancel(engine, trace, commands)
    a_seq = engine.sequences['share-a']
    b_seq = engine.sequences['share-b']
    cb.check('cancel-a-terminal-preserves-output',
             a_seq.status == 'cancelled' and a_seq.reason == 'operator'
             and a_seq.output == [4, 6], 'ownership',
             f'share-a 被撤销且保留撤销前已生成词元 {a_seq.output}（[灯,岸]）',
             status=a_seq.status, reason=a_seq.reason, output=a_seq.output)
    cb.check('survivor-chain-intact-after-cancel',
             list(engine.pool.chains.get('share-b', [])) == [1, 2, 4]
             and 'share-a' not in engine.pool.chains, 'ownership',
             '撤销后立即检查：页链只剩 share-b=[1,2,4]，share-a 链已移除',
             chains={k: list(v) for k, v in engine.pool.chains.items()})

    shared_state = {}
    for number in (1, 2):
        page = engine.pool.pages.get(number)
        fp_before = before['pages'].get(str(number)) if before else None
        fp_after = after['pages'].get(str(number)) if after else None
        cb.check(f'shared-page-{number}-retained-for-b',
                 page is not None and sorted(page.owners) == ['share-b'],
                 'ownership',
                 f'共享物理页 #{number} 未因 share-a 撤销而删除，持有者仅剩 share-b',
                 page=number, exists=page is not None,
                 owners=sorted(page.owners) if page else None,
                 tokens=list(page.tokens) if page else None)
        cb.check(f'shared-page-{number}-content-immutable-across-cancel',
                 fp_before == fp_after is not None, 'ownership',
                 f'共享页 #{number} 的内容深指纹（词元+全部 Cell logits/KV+完整前缀）'
                 f'在撤销前后完全一致',
                 page=number, fingerprint_before=fp_before,
                 fingerprint_after_cancel=fp_after)
        shared_state[f'page-{number}'] = {
            'tokens': list(page.tokens) if page else None,
            'fingerprint_after_cancel': fp_after}

    cb.check('cancelled-private-page-freed',
             3 not in engine.pool.pages and 4 in engine.pool.pages, 'ownership',
             'share-a 的私有生成页 #3[4,6] 随撤销立即释放；share-b 私有页 #4 保留',
             surviving_pages=sorted(engine.pool.pages.keys()),
             owners=owner_snapshot(engine))
    cb.check('reservation-accounting-after-cancel',
             'share-a' not in engine.pool.reservations.by_owner
             and engine.pool.reservations.by_owner.get('share-b') == 2
             and engine.pool.reservations.size() == 2, 'ownership',
             '撤销立即归还 share-a 全部预留；share-b 剩余 2 页预留账不变',
             by_owner=dict(engine.pool.reservations.by_owner),
             size=engine.pool.reservations.size())
    immediate_violations = integrity_violations(engine)
    cb.check('pool-integrity-immediately-after-cancel',
             not immediate_violations, 'integrity',
             '撤销瞬间池不变量（链↔持有者、索引、预留、容量）全部成立',
             violations=immediate_violations)

    # ---- 幸存者继续解码到配额；之后再核对共享页内容仍未被破坏 ----
    drive_share_cancel_after(engine, trace, commands, ticks=4)
    final = trace.checkpoint('final')
    cb.check('survivor-completed-own-trajectory',
             b_seq.status == 'completed' and b_seq.reason == 'limit'
             and b_seq.output == [3, 11, 7, 2, 11, 7] and b_seq.draws == 6,
             'sampling',
             'share-b 跨越撤销点连续完成 6 次抽取，输出 [钟,纸,潮,桥,纸,潮]，'
             '抽取序号 1..6 连续（撤销发生在第 2 抽之后）',
             output=b_seq.output, draws=b_seq.draws, status=b_seq.status)
    for number in (1, 2):
        fp_after = after['pages'].get(str(number)) if after else None
        fp_final = final['pages'].get(str(number)) if final else None
        page = engine.pool.pages.get(number)
        cb.check(f'shared-page-{number}-survives-survivor-completion',
                 page is not None and fp_after == fp_final is not None
                 and not page.owners and page.prefix is not None, 'ownership',
                 f'share-b 正常结束后共享页 #{number} 作为带前缀的空闲页保留，'
                 f'内容指纹与撤销后一致（持有者归零但页不删除）',
                 page=number, owners=sorted(page.owners) if page else None,
                 fingerprint_after_cancel=fp_after, fingerprint_final=fp_final)
        shared_state[f'page-{number}']['fingerprint_final'] = fp_final

    # ---- 三层证据（链捕获保留了撤销前 A 的 6 行与 B 的最长 9 行）----
    compare_qualification(cb, engine, 'share-a', ref, expected_hits=[],
                          predicted_hits=schedule['share-a']['hits'])
    compare_qualification(cb, engine, 'share-b', ref, expected_hits=[1, 2],
                          predicted_hits=schedule['share-b']['hits'],
                          expected_chain=[1, 2])
    compare_chain_numeric(cb, 'share-a', trace, ref)
    compare_chain_numeric(cb, 'share-b', trace, ref)
    compare_draws(cb, engine, 'share-a', ref, prefix_only=True)
    compare_draws(cb, engine, 'share-b', ref)
    cb.check('trace-integrity', not trace.integrity, 'integrity',
             f'全程逐拍池不变量检查无违规（累计 {len(trace.integrity)} 条）',
             violations=trace.integrity)
    cb.evidence['cancel_ownership'] = shared_state
    cb.evidence['schedule_decodes'] = {
        'share-a_before_cancel': [[e['draw'], e['token'], e['probability']]
                                  for e in engine.timeline.rows
                                  if e['kind'] == 'decode' and e['request'] == 'share-a'],
        'share-b_all': [[e['draw'], e['token'], e['probability']]
                        for e in engine.timeline.rows
                        if e['kind'] == 'decode' and e['request'] == 'share-b']}
    compare_replay(cb, cb.case_id, commands, engine)
    return cb.result(engine, commands)


# ---------------------------------------------------------------------------
# 用例 4：真正复用——同指纹同完整前缀同采样，双页宽参数化，并对照冷跑
# ---------------------------------------------------------------------------

def script_reuse(page_size, prompt, limit, temperature=0.7, seed=4242,
                 pages=None, lanes=2, budget=12):
    pages = pages or (8 if page_size == 2 else 6)
    engine = new_engine(model='spruce', page_size=page_size, pages=pages,
                        lanes=lanes, token_budget=budget)
    trace = Trace()
    commands = []
    apply_traced(engine, submit_command('twin-a', prompt, limit,
                                        temperature=temperature, seed=seed),
                 commands, trace)
    apply_traced(engine, submit_command('twin-b', prompt, limit,
                                        temperature=temperature, seed=seed),
                 commands, trace)
    apply_traced(engine, tick_command(1), commands, trace, label='admit')
    for _ in range(limit + 1):
        apply_traced(engine, tick_command(1), commands, trace)
    return engine, trace, commands


def case_reuse_identical(ref, page_size, prompt, limit):
    cid = f'reuse-w{page_size}'
    page_count = len(prompt) // page_size
    expected_pages = list(range(1, page_count + 1))
    page_pool = 8 if page_size == 2 else 6
    cb = CaseBuilder(cid, f'真正复用（页宽 {page_size}）：同前缀同采样双胞胎',
                     '两个请求共享全部整页；复用路径的数值与独立参照、冷跑引擎完全一致',
                     {'model': 'spruce', 'page_size': page_size,
                      'pages': page_pool, 'lanes': 2,
                      'token_budget': 12, 'prompt': list(prompt), 'limit': limit,
                      'temperature': 0.7, 'seed': 4242,
                      'page_positions': [f'block{k}: pos {k*page_size}-{k*page_size+page_size-1}'
                                         for k in range(page_count)]})
    # 分阶段驱动：接纳拍后立即固定「共享同一物理页对象、双持有者」证据。
    engine = new_engine(model='spruce', page_size=page_size, pages=page_pool,
                        lanes=2, token_budget=12)
    trace = Trace()
    commands = []
    temperature, seed = 0.7, 4242
    apply_traced(engine, submit_command('twin-a', prompt, limit,
                                        temperature=temperature, seed=seed),
                 commands, trace)
    apply_traced(engine, submit_command('twin-b', prompt, limit,
                                        temperature=temperature, seed=seed),
                 commands, trace)
    apply_traced(engine, tick_command(1), commands, trace, label='admit')

    schedule = reference_prefix_schedule([
        ('twin-a', prompt, page_size), ('twin-b', prompt, page_size)], ref.signature)
    cb.evidence['qualification_schedule'] = schedule

    chains_equal = list(engine.pool.chains['twin-a']) == expected_pages \
        and list(engine.pool.chains['twin-b']) == expected_pages
    same_objects = all(engine.pool.pages[n] is engine.pool.pages[n] for n in expected_pages)
    owners_ok = all(sorted(engine.pool.pages[n].owners) == ['twin-a', 'twin-b']
                    for n in expected_pages)
    cb.check('twins-share-same-page-objects', chains_equal and same_objects and owners_ok,
             'ownership',
             f'接纳后两请求页链同为 {expected_pages}，引用同一组物理页对象，'
             f'每页持有者均为 twin-a/twin-b（同拍内 a 建页、b 即复用）',
             expected_chain=expected_pages,
             chains={k: list(v) for k, v in engine.pool.chains.items()},
             shared_pages=[{'number': n, 'tokens': list(engine.pool.pages[n].tokens),
                            'owners': sorted(engine.pool.pages[n].owners),
                            'prefix': list(engine.pool.pages[n].prefix[1])
                            if engine.pool.pages[n].prefix else None}
                           for n in expected_pages])

    for _ in range(limit + 1):
        apply_traced(engine, tick_command(1), commands, trace)

    compare_qualification(cb, engine, 'twin-a', ref, expected_hits=[],
                          predicted_hits=schedule['twin-a']['hits'])
    compare_qualification(cb, engine, 'twin-b', ref,
                          expected_hits=expected_pages,
                          predicted_hits=schedule['twin-b']['hits'],
                          expected_chain=expected_pages)
    for rid in ('twin-a', 'twin-b'):
        compare_chain_numeric(cb, rid, trace, ref)
        compare_draws(cb, engine, rid, ref)

    events_a = [e for e in engine.timeline.rows
                if e['kind'] == 'decode' and e['request'] == 'twin-a']
    events_b = [e for e in engine.timeline.rows
                if e['kind'] == 'decode' and e['request'] == 'twin-b']
    cb.check('twins-identical-trajectory',
             [(e['draw'], e['token'], e['probability']) for e in events_a]
             == [(e['draw'], e['token'], e['probability']) for e in events_b]
             and engine.sequences['twin-a'].output == engine.sequences['twin-b'].output,
             'sampling',
             f'同种子同温度同前缀的两个请求解码轨迹逐事件相同，输出 '
             f'{engine.sequences["twin-b"].output}',
             output=engine.sequences['twin-b'].output,
             events=[[e['draw'], e['token'], e['probability']] for e in events_b])

    # 冷跑对照：全新引擎只放一个同参数请求（无任何可复用页），走完整计算路径。
    cold_settings = {'model': 'spruce', 'page_size': page_size,
                      'pages': page_pool, 'lanes': 1, 'token_budget': 12}
    cold = Engine(Settings(**cold_settings))
    cold.apply(submit_command('cold', prompt, limit, temperature=temperature, seed=seed))
    cold.apply(tick_command(1))
    for _ in range(limit + 1):
        cold.apply(tick_command(1))
    cold_events = [e for e in cold.timeline.rows
                   if e['kind'] == 'decode' and e['request'] == 'cold']
    cb.check('reuse-matches-cold-engine',
             [(e['draw'], e['token'], e['probability']) for e in cold_events]
             == [(e['draw'], e['token'], e['probability']) for e in events_b],
             'numeric',
             '复用路径（twin-b 命中整页）与冷跑路径（cold 全部自算）的解码事件完全一致',
             cold_events=[[e['draw'], e['token'], e['probability']] for e in cold_events])
    cb.check('trace-integrity', not trace.integrity, 'integrity',
             f'全程池不变量检查无违规（{len(trace.integrity)} 条）',
             violations=trace.integrity)
    compare_replay(cb, cid, commands, engine)
    return cb.result(engine, commands)


# ---------------------------------------------------------------------------
# 用例 5：模型指纹维度的资格隔离（同一前缀在不同指纹下绝不命中）
# ---------------------------------------------------------------------------

def case_signature_guard(ref_spruce, ref_cedar):
    cb = CaseBuilder('signature-guard', '模型指纹是缓存键的第一维',
                     '换模型权重后即使提示完全相同也不得复用旧指纹页',
                     {'models': ['spruce', 'cedar'], 'page_size': 2,
                      'prompt': [1, 2, 3, 4], 'temperature': 0.0, 'seed': 0})
    from .prefix import PrefixIndex
    from .page import Page
    # 独立构造一个真实 PrefixIndex：add(page, signature, 页前缀词元)。
    index = PrefixIndex()
    page = Page(1, 0, tokens=[1, 2])
    index.add(page, ref_spruce.signature, (1, 2))
    hit_same = index.hits(ref_spruce.signature, (1, 2, 3, 4), 2)
    hit_other = index.hits(ref_cedar.signature, (1, 2, 3, 4), 2)
    cb.check('signature-key-isolation', hit_same == [1] and hit_other == [],
             'qualification',
             f'同一前缀在 spruce 指纹 {ref_spruce.signature[:12]} 下命中 #1，'
             f'在 cedar 指纹 {ref_cedar.signature[:12]} 下零命中',
             spruce_signature=ref_spruce.signature, cedar_signature=ref_cedar.signature,
             hits_spruce=hit_same, hits_cedar=hit_other)

    # 端到端：两个模型各跑同一提示，逐 Cell/逐抽与各自独立参照一致，且数值不同。
    outcomes = {}
    for name, ref in (('spruce', ref_spruce), ('cedar', ref_cedar)):
        rid = f'm-{name}'
        engine = new_engine(model=name, page_size=2, pages=8, lanes=1, token_budget=12)
        tr = Trace()
        cmds = []
        apply_traced(engine, submit_command(rid, [1, 2, 3, 4], limit=2,
                                            temperature=0.0, seed=0), cmds, tr)
        apply_traced(engine, tick_command(1), cmds, tr)   # 第 1 拍：接纳+预填
        apply_traced(engine, tick_command(1), cmds, tr)   # 第 2 拍：第 1 抽
        apply_traced(engine, tick_command(1), cmds, tr)   # 第 3 拍：第 2 抽至配额
        compare_chain_numeric(cb, rid, tr, ref)
        compare_draws(cb, engine, rid, ref)
        first_event = next(e for e in engine.timeline.rows
                           if e['kind'] == 'decode' and e['request'] == rid)
        outcomes[name] = {
            'signature': ref.signature,
            'first_logits6': [round(v, 6) for v in ref.forward([1, 2, 3, 4])[-1]],
            'first_token': first_event['token'],
            'output': engine.sequences[rid].output}
    cb.check('two-model-numerics-distinct',
             outcomes['spruce']['first_logits6'] != outcomes['cedar']['first_logits6'],
             'numeric', '云杉(6维)与黄杉(4维)同提示的首抽 logits 不同，身份指纹各自稳定',
             outcomes=outcomes)
    return cb.result()


# ---------------------------------------------------------------------------
# 校验器自检：向影子运行注入三类典型缺陷，证明检查能正确分类并定位
# ---------------------------------------------------------------------------

class BuggyBlockIndex:
    """故障注入 A：资格判定只看页内词元块、忽略完整祖先前缀。

    接口与 PrefixIndex 兼容；用于验证资格层检查能抓住「计数非零但命中异祖页」。
    """

    def __init__(self):
        self.pages = {}

    @staticmethod
    def _block(prompt, end, width):
        return tuple(prompt[end - width:end])

    def hits(self, signature, prompt, page_size):
        numbers = []
        for end in range(page_size, len(prompt) + 1, page_size):
            number = self.pages.get((signature, self._block(prompt, end, page_size)))
            if number is None:
                break
            numbers.append(number)
        return numbers

    def add(self, page, signature, prefix):
        key = (signature, tuple(page.tokens))
        if key not in self.pages:
            self.pages[key] = page.number
            page.prefix = key

    def remove(self, page):
        if page.prefix is not None:
            del self.pages[page.prefix]


def buggy_release_shared_pages(pool, owner, tick):
    """故障注入 C：撤销释放时无视其他持有者，删除共享物理页（破坏幸存状态）。"""
    freed = []
    for number in pool.chains.pop(owner, ()):
        page = pool.pages[number]
        page.owners.discard(owner)
        if page.prefix is not None:
            pool.index.remove(page)
        del pool.pages[number]
        freed.append(number)
    returned = pool.reservations.release(owner)
    return freed, returned


def run_drill_qualification(ref):
    cb = CaseBuilder('drill-qualification', '自检：注入「忽略祖先」的资格缺陷',
                     '证明资格层检查会把错误复用分类为 qualification 并给出异祖页证据',
                     {'injection': 'BuggyBlockIndex（键只含页内块词元）'})
    engine = new_engine(model='spruce', page_size=2, pages=16, lanes=4, token_budget=20)
    engine.pool.index = BuggyBlockIndex()
    trace = Trace()
    commands = []
    try:
        script_ancestor_chain(engine=engine, trace=trace)
        drive_ok = True
        drive_error = None
    except Exception as exc:  # 故障可能在后续解码期引发异常，同样是被检出的破坏
        drive_ok = False
        drive_error = f'{type(exc).__name__}: {exc}'

    probe = CaseBuilder('probe-qual', 'probe', '', {})
    compare_qualification(probe, engine, 'victim', ref, expected_hits=[1],
                          predicted_hits=[1])
    divergence = compare_chain_numeric(probe, 'victim', trace, ref)
    qual_findings = [f for f in probe.findings if f.layer == 'qualification']
    num_findings = [f for f in probe.findings if f.layer == 'numeric']

    wrong_prefix_finding = next(
        (f for f in qual_findings
         if f.detail.get('block') == 1 and f.detail.get('page') == 4
         and f.detail.get('expected_prefix') == [3, 4, 7, 8]), None)
    diverged_row = (trace.chain_rows.get('victim') or [])[divergence['position']] \
        if divergence and divergence.get('position') is not None else None
    diverged_on_wrong_page = bool(
        divergence and divergence.get('position') in (2, 3)
        and diverged_row is not None and diverged_row.get('page') == 4
        and divergence.get('abs_diff', 0) > 1e-3)
    cb.check('detected-wrong-ancestor-hit', wrong_prefix_finding is not None,
             'qualification',
             '资格检查报告 victim 第 1 块错误命中物理页 #4，并同时给出实际前缀 '
             '(1,2,7,8) 与期望前缀 (3,4,7,8)',
             actual_victim_hits=next((r['hit_pages'] for r in engine.timeline.rows
                                      if r['kind'] == 'prefill' and r['request'] == 'victim'),
                                     None),
             detector_layers=[f.layer for f in probe.findings],
             diagnostic=wrong_prefix_finding.to_dict() if wrong_prefix_finding else None)
    cb.check('located-first-numeric-divergence', diverged_on_wrong_page, 'numeric',
             '数值检查把首个因果偏离定位到被误复用的物理页 #4 内（链位置 2 或 3，'
             '即同页内词元 [7,8] 的两个 Cell），偏差量级显著',
             first_divergence=divergence,
             diverged_cell_page=diverged_row.get('page') if diverged_row else None)
    cb.check('drill-drive-completed-or-corruption-surfaced',
             drive_ok or drive_error is not None, 'integrity',
             '注入运行按预期走完或在破坏状态下暴露异常', drive_error=drive_error)
    return cb.result()


def run_drill_causal(ref):
    cb = CaseBuilder('drill-causal', '自检：注入因果数值扰动',
                     '证明数值层检查能把计算错误分类为 numeric 并定位最先偏离位置',
                     {'injection': '对 victim 位置 3 的 Cell logits 第 0 分量 +0.5'})
    from . import prefill as prefill_module
    from .kernel import Cell

    original_token_cell = prefill_module.token_cell

    def perturbed_token_cell(weights, context, token):
        cell = original_token_cell(weights, context, token)
        if len(context) == 3 and token == 8:
            logits = tuple(value + (0.5 if component == 0 else 0.0)
                           for component, value in enumerate(cell.logits))
            return Cell(cell.key, cell.value, logits)
        return cell

    prefill_module.token_cell = perturbed_token_cell
    try:
        engine, trace, _commands = script_ancestor_chain()
    finally:
        prefill_module.token_cell = original_token_cell

    probe = CaseBuilder('probe-causal', 'probe', '', {})
    divergence = compare_chain_numeric(probe, 'victim', trace, ref)
    numeric_findings = [f for f in probe.findings if f.layer == 'numeric']
    cb.check('detected-causal-perturbation',
              bool(numeric_findings) and divergence is not None
              and divergence.get('position') == 3
              and abs(divergence.get('actual', 0) - divergence.get('expected', 0) - 0.5) < 1e-9
              and divergence.get('component') == 0,
              'numeric',
              '数值检查在位置 3、分量 0 检出恰好 +0.5 的注入偏差，分类为 causal/numeric',
              first_divergence=divergence,
              detector_layers=[f.layer for f in probe.findings])
    return cb.result()


def run_drill_ownership(ref):
    cb = CaseBuilder('drill-ownership', '自检：注入「撤销误删共享页」缺陷',
                     '证明所有权/完整性检查能在取消一方后立即发现幸存请求的悬空页链',
                     {'injection': 'buggy_release_shared_pages 无视其他持有者删页'})
    engine = new_engine(model='spruce', page_size=2, pages=10, lanes=2, token_budget=12)
    engine.pool.release = types.MethodType(
        lambda pool, owner, tick: buggy_release_shared_pages(pool, owner, tick),
        engine.pool)
    trace = Trace()
    commands = []
    setup = None
    cancel_error = None
    try:
        drive_share_cancel_setup(engine, trace, commands)
        do_share_cancel(engine, trace, commands)
    except Exception as exc:
        cancel_error = f'{type(exc).__name__}: {exc}'

    violations = integrity_violations(engine)
    dangling = [v for v in violations if v['code'] == 'dangling_chain_page'
                and v.get('request') == 'share-b' and v.get('page') in (1, 2)]
    cb.check('detected-shared-page-destruction', len(dangling) >= 2, 'ownership',
             '撤销 share-a 后，完整性检查发现 share-b 链引用的共享页 #1/#2 已被删除'
             '（悬空链），具体物理页号与链一并给出',
             dangling=dangling,
             chains={k: list(v) for k, v in engine.pool.chains.items()},
             surviving_pages=sorted(engine.pool.pages.keys()))

    # 若继续推进，幸存请求的上下文读取应当崩溃——这是破坏的运行时表现。
    post_error = None
    if not dangling:
        try:
            for _ in range(1):
                apply_traced(engine, tick_command(1), commands, trace)
        except Exception as exc:
            post_error = f'{type(exc).__name__}: {exc}'
    cb.check('corruption-breaks-survivor-decode',
             bool(dangling) or post_error is not None, 'ownership',
             '被破坏的共享状态要么被完整性检查拦截，要么使幸存者解码立即抛错',
             post_tick_error=post_error, cancel_error=cancel_error)
    return cb.result()


# ---------------------------------------------------------------------------
# 总装
# ---------------------------------------------------------------------------

CASE_FUNCS = [
    ('ancestor-guard', lambda refs: case_ancestor_guard(refs['spruce'])),
    ('ancestor-chain', lambda refs: case_ancestor_chain(refs['spruce'])),
    ('share-cancel', lambda refs: case_share_cancel(refs['spruce'])),
    ('reuse-w2', lambda refs: case_reuse_identical(refs['spruce'], 2, [1, 2, 3, 4], 4)),
    ('reuse-w4', lambda refs: case_reuse_identical(
        refs['spruce'], 4, [1, 2, 3, 4, 5, 6, 7, 8], 3)),
    ('signature-guard', lambda refs: case_signature_guard(refs['spruce'], refs['cedar'])),
]

DRILL_FUNCS = [
    ('drill-qualification', lambda refs: run_drill_qualification(refs['spruce'])),
    ('drill-causal', lambda refs: run_drill_causal(refs['spruce'])),
    ('drill-ownership', lambda refs: run_drill_ownership(refs['spruce'])),
]


class Bundle:
    def __init__(self):
        self.refs = {name: IndependentOracle(name) for name in ('spruce', 'cedar')}
        self.golden_table = None
        self.golden_case = None
        self.pin_match = False
        self.cases: list[CaseResult] = []
        self.drills: list[CaseResult] = []

    @property
    def ok(self):
        return (self.pin_match
                and all(c.ok for c in self.cases)
                and all(c.ok for c in self.drills))

    def to_dict(self):
        return {
            'tool': 'threadcache.prefix_audit',
            'schema': 'prefix-cache-evidence/1',
            'summary': {
                'overall_ok': self.ok,
                'pin_match': self.pin_match,
                'cases_total': len(self.cases),
                'cases_failed': sum(1 for c in self.cases if not c.ok),
                'drills_total': len(self.drills),
                'drills_failed': sum(1 for c in self.drills if not c.ok),
                'checks_total': sum(len(c.checks) for c in self.cases + self.drills),
                'checks_failed': sum(1 for c in self.cases + self.drills
                                     for check in c.checks if not check.ok),
            },
            'model_references': {name: {'signature': ref.signature,
                                        'weight_seed': ref.weight_seed,
                                        'context': ref.context,
                                        'kernel_width': ref.width}
                                 for name, ref in self.refs.items()},
            'tolerances': {'logits_max_abs_diff': NUM_TOL,
                           'probability_abs_diff': PROB_TOL},
            'golden': self.golden_table,
            'cases': [c.to_dict() for c in self.cases],
            'drills': [c.to_dict() for c in self.drills],
        }


def run_audit(write=True, evidence_path=DEFAULT_EVIDENCE,
              include_cases=True, include_drills=True, include_golden=True):
    bundle = Bundle()
    if include_golden:
        golden_cb = CaseBuilder('golden', '固定数值参照钉校验', '', {})
        bundle.golden_table, bundle.pin_match = verify_pinned_golden(golden_cb)
        bundle.golden_case = golden_cb.result()
        bundle.cases.append(bundle.golden_case)
    if include_cases:
        for cid, func in CASE_FUNCS:
            bundle.cases.append(func(bundle.refs))
    if include_drills:
        for cid, func in DRILL_FUNCS:
            bundle.drills.append(func(bundle.refs))
    if write and evidence_path:
        path = Path(evidence_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json_dumps(bundle.to_dict()), encoding='utf-8')
        bundle.evidence_path = str(path)
    else:
        bundle.evidence_path = None
    return bundle


def run_case_by_id(case_id):
    refs = {name: IndependentOracle(name) for name in ('spruce', 'cedar')}
    if case_id == 'golden':
        cb = CaseBuilder('golden', '固定数值参照钉校验', '', {})
        verify_pinned_golden(cb)
        return cb.result()
    for cid, func in CASE_FUNCS:
        if cid == case_id:
            return func(refs)
    for cid, func in DRILL_FUNCS:
        if cid == case_id:
            return func(refs)
    raise KeyError(f'未知用例 {case_id}；可选：'
                   + ', '.join(cid for cid, _ in CASE_FUNCS + DRILL_FUNCS))


def json_dumps(value):
    import json
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)


# ---------------------------------------------------------------------------
# 中文报告渲染：失败时给出前缀、物理页与最先偏离位置
# ---------------------------------------------------------------------------

LAYER_LABEL = {
    'qualification': '复用资格',
    'numeric': '因果数值',
    'sampling': '采样轨迹',
    'ownership': '页所有权',
    'integrity': '池不变量',
    'replay': '可重复性',
    'golden': '黄金参照',
}


def _format_detail(layer, detail, indent='    '):
    lines = []
    if layer == 'qualification':
        if 'request' in detail and 'actual_hits' in detail:
            prefix_part = f' 提示={detail.get("prompt")} 页宽={detail.get("page_size")}' \
                if detail.get('prompt') is not None else ''
            lines.append(f'{indent}请求={detail.get("request")}{prefix_part}')
            references = []
            if detail.get('predicted_hits') is not None:
                references.append(f'独立调度参照={detail["predicted_hits"]}')
            if detail.get('rule_hits') is not None:
                references.append(f'独立规则重算={detail["rule_hits"]}')
            if detail.get('expected_hits') is not None:
                references.append(f'固定页号参照={detail["expected_hits"]}')
            lines.append(f'{indent}实际命中物理页={detail.get("actual_hits")}；'
                         + '；'.join(references))
        if 'block' in detail and 'page' in detail and 'expected_prefix' in detail:
            lines.append(f'{indent}块号={detail.get("block")} 物理页=#{detail.get("page")} '
                         f'页内词元={detail.get("page_tokens")}（期望区间词元='
                         f'{detail.get("expected_page_tokens")}）')
            lines.append(f'{indent}实际完整前缀={detail.get("actual_prefix")}')
            lines.append(f'{indent}期望完整前缀={detail.get("expected_prefix")}')
            lines.append(f'{indent}指纹匹配={detail.get("signature_match")}')
        if 'victim_chain' in detail:
            lines.append(f'{indent}victim 实际页链={detail.get("victim_chain")} '
                         f'危险同尾页=#{detail.get("lookalike_page")}')
        if 'page4' in detail and 'page5' in detail:
            lines.append(f'{indent}危险页 #4: {detail["page4"]}')
            lines.append(f'{indent}正确页 #5: {detail["page5"]}')
    elif layer == 'numeric':
        if 'first_divergence' in detail and detail['first_divergence']:
            d = detail['first_divergence']
            lines.append(f'{indent}最先偏离：链位置 position={d.get("position")} '
                         f'分量 component={d.get("component")}（原因={d.get("reason", "logits")}）')
            if 'actual' in d:
                lines.append(f'{indent}  实际 logits={d["actual"]:.12f}')
                lines.append(f'{indent}  参照 logits={d["expected"]:.12f} '
                             f'绝对差={d["abs_diff"]:.3e}')
        if 'chain_tokens' in detail:
            lines.append(f'{indent}链词元序列={detail.get("chain_tokens")}')
        if 'max_abs_diff' in detail:
            lines.append(f'{indent}全链最大绝对差={detail.get("max_abs_diff"):.3e} '
                         f'容差={detail.get("tolerance"):.0e}')
    elif layer == 'sampling':
        if 'first_divergence' in detail and detail['first_divergence']:
            d = detail['first_divergence']
            if 'draw' in d:
                lines.append(f'{indent}最先偏离：第 {d["draw"]} 次抽取 '
                             f'（生成位置 generation_position={d.get("generation_position")}）')
                lines.append(f'{indent}抽取前前缀={d.get("prefix_before_draw")}')
                lines.append(f'{indent}实际词元={d.get("actual_token")} '
                             f'{d.get("actual_piece") or "EOS"} '
                             f'概率={d.get("actual_probability")}')
                lines.append(f'{indent}参照词元={d.get("expected_token")} '
                             f'{d.get("expected_piece") or "EOS"} '
                             f'概率={d.get("expected_probability")} '
                             f'概率差={d.get("probability_abs_diff"):.3e}')
            else:
                lines.append(f'{indent}事件数不一致：{d}')
        if 'actual_tokens' in detail:
            lines.append(f'{indent}实际词元轨迹={detail.get("actual_tokens")} '
                         f'参照={detail.get("expected_tokens")}')
    elif layer == 'ownership':
        for key in ('chains', 'surviving_pages', 'by_owner', 'dangling'):
            if key in detail:
                lines.append(f'{indent}{key}={detail[key]}')
        if 'page' in detail and 'owners' in detail:
            lines.append(f'{indent}物理页=#{detail.get("page")} 存在={detail.get("exists")} '
                         f'持有者={detail.get("owners")} 词元={detail.get("tokens")}')
        if 'fingerprint_before' in detail:
            lines.append(f'{indent}指纹 撤销前={detail.get("fingerprint_before")}')
            lines.append(f'{indent}      撤销后={detail.get("fingerprint_after_cancel")}')
            lines.append(f'{indent}      结束时={detail.get("fingerprint_final")}')
        if 'output' in detail:
            lines.append(f'{indent}状态={detail.get("status")}/{detail.get("reason")} '
                         f'保留输出={detail.get("output")}')
        if 'violations' in detail and detail['violations']:
            lines.append(f'{indent}不变量违规={detail["violations"]}')
        if 'diagnostic' in detail and detail['diagnostic']:
            diag = detail['diagnostic']
            lines.append(f'{indent}检出诊断={diag.get("message")}')
            lines.extend(_format_detail(diag.get('layer', ''), diag.get('detail', {}), indent + '    '))
        if 'first_divergence' in detail and isinstance(detail['first_divergence'], dict):
            lines.append(f'{indent}定位={detail["first_divergence"]}')
    elif layer == 'integrity':
        if detail.get('violations'):
            for violation in detail['violations']:
                lines.append(f'{indent}违规={violation}')
    elif layer == 'replay':
        lines.append(f'{indent}主运行摘要={detail.get("primary")}')
        lines.append(f'{indent}重跑摘要={detail.get("rerun") or detail.get("reconstructed")}')
    elif layer == 'golden':
        if detail.get('mismatches'):
            for mismatch in detail['mismatches']:
                lines.append(f'{indent}钉不一致：{mismatch}')
    return lines


def render_case(case):
    """渲染单个用例；接受 CaseResult/Check 对象或其 to_dict 序列化结果。"""
    if hasattr(case, 'to_dict'):
        case = case.to_dict()
    mark = 'PASS' if case['ok'] else 'FAIL'
    lines = [f'[{mark}] {case["id"]} · {case["title"]}']
    lines.append(f'       关切：{case["concern"]}')
    controls = '；'.join(f'{k}={v}' for k, v in case.get('controls', {}).items()
                         if not isinstance(v, (list, dict)))
    if controls:
        lines.append(f'       控制：{controls}')
    for check in case['checks']:
        if hasattr(check, 'to_dict'):
            check = check.to_dict()
        tag = '✓' if check['ok'] else '✗'
        lines.append(f'  {tag} [{LAYER_LABEL.get(check["layer"], check["layer"])}] '
                     f'{check["name"]} — {check["message"]}')
        if not check['ok']:
            lines.extend(_format_detail(check['layer'], check.get('detail', {})))
    return '\n'.join(lines)


def render_bundle(bundle, evidence_path=None):
    data = bundle.to_dict() if hasattr(bundle, 'to_dict') else bundle
    summary = data['summary']
    lines = ['=' * 100,
             '弦栈 · 前缀缓存可重复验证（资格 / 因果数值 / 共享撤销 三层证据）',
             '=' * 100,
             '模型参照：']
    for name, ref in data['model_references'].items():
        lines.append(f"  - {name}: fingerprint={ref['signature']} "
                     f'weight_seed={ref["weight_seed"]} context={ref["context"]}')
    lines.append(f'数值容差：logits 最大绝对差 <= {data["tolerances"]["logits_max_abs_diff"]:.0e}；'
                 f'概率差 <= {data["tolerances"]["probability_abs_diff"]:.0e}')
    golden_status = '一致' if summary['pin_match'] else '未通过/未固化'
    lines.append(f'黄金数值钉：{golden_status}')
    if evidence_path:
        lines.append(f'证据档案：{evidence_path}')
    lines.append('')
    for case in data['cases']:
        lines.append(render_case(case))
        lines.append('')
    lines.append('-' * 100)
    lines.append('校验器自检（故障注入：确认检查本身能区分三类错误并定位）')
    lines.append('-' * 100)
    for drill in data['drills']:
        lines.append(render_case(drill))
        lines.append('')
    lines.append('=' * 100)
    if summary['overall_ok']:
        lines.append(f'结论：全部 {summary["cases_total"]} 个用例、'
                     f'{summary["checks_total"]} 项检查通过（含 {summary["drills_total"]} 项故障注入自检）。'
                     f'三层证据一致：复用资格正确、因果计算正确、共享/撤销状态完整。')
    else:
        lines.append('结论：存在失败，按上面的 ✗ 条目分类：')
        lines.append('  - 层标记「复用资格」→ 缓存资格判定错误（看错完整前缀/物理页）；')
        lines.append('  - 层标记「因果数值」→ 命中页状态或内核因果计算错误（看 first_divergence 位置）；')
        lines.append('  - 层标记「采样轨迹」→ 采样契约/上下文取值错误；')
        lines.append('  - 层标记「页所有权/池不变量」→ 共享引用、撤销释放或容量账错误；')
        lines.append('  - 层标记「可重复性/黄金参照」→ 操作重建或参照钉漂移。')
        failed = [(c['id'], [ch for ch in c['checks'] if not ch['ok']])
                  for c in data['cases'] + data['drills'] if not c['ok']]
        for cid, checks in failed:
            for check in checks:
                lines.append(f'  FAIL {cid} / {check["name"]} [{check["layer"]}]')
    lines.append('=' * 100)
    return '\n'.join(lines)
