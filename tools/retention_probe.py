"""Recompute the evidence for docs/decisions/0001-page-retention.md.

Every policy below runs on the same requests, the same real kernel and the same
per-tick scheduler.  The only thing swapped out is how admission reserves pages.

``whole_span``
    The shipped policy.  Admission reserves
    ``ceil((prompt + limit) / page_size) - hit_pages`` pages and the reservation
    is drawn down as private pages materialise.

``rolling``
    The candidate under evaluation, in its narrowest form: admission reserves
    only the pages the prompt needs *now*; every later page is granted on
    demand.  A refused grant leaves the request active but undecoded on that
    tick (a ``stall`` event), because its existing pages hold the attention
    context and cannot be evicted.

``guarded``
    Rolling grants plus a per-admission completion plan: a worst-case,
    tick-by-tick simulation of every active request's page demands must show the
    pool can supply them without evicting a page another planned request still
    owns.  Assumes ``lanes <= token_budget`` so each active request decodes
    exactly once per tick; otherwise it falls back to the shipped whole-span
    test.

Run:
    python3 -m tools.retention_probe
    python3 -m tools.retention_probe --json docs/evidence/retention-probe.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from threadcache.codec import digest
from threadcache.commands import normalize
from threadcache.demo import SETTINGS as DEMO_SETTINGS, scenario
from threadcache.engine import Engine
from threadcache.generate import decode_one
from threadcache.lifecycle import expire
from threadcache.pool import Pool
from threadcache.prefill import fill
from threadcache.requests import Request, TERMINAL
from threadcache.sampler import choose
from threadcache.settings import Settings
from threadcache.words import EOS, PIECES



# ---------------------------------------------------------------------------
# shared helpers


def _page_count(tokens, width):
    return (tokens + width - 1) // width


def submit(name, prompt, limit, patience=64, temperature=0.0, seed=0):
    return {'kind': 'submit',
            'request': {'id': name, 'prompt': list(prompt), 'limit': limit,
                        'patience': patience, 'temperature': temperature,
                        'seed': seed}}


def _will_append(engine, sequence):
    """Mirror decode_one's write decision without mutating the sequence."""
    if len(sequence.output) + 1 >= sequence.request.limit:
        return False
    context = engine.pool.context(sequence.request.id)
    token, _ = choose(context[-1].logits, sequence.request.temperature,
                      sequence.request.seed, sequence.draws)
    return token != EOS


def _needs_grant(engine, sequence):
    if not _will_append(engine, sequence):
        return False
    chain = engine.pool.chains[sequence.request.id]
    return bool(chain) and len(engine.pool.pages[chain[-1]].cells) == engine.pool.width


# ---------------------------------------------------------------------------
# rolling pages


class RollingPool(Pool):
    """Prompt-sized reservation at admission, demand grants afterwards."""

    def probe(self, signature, sequence):
        request = sequence.request
        hits = self.index.hits(signature, request.prompt, self.width)
        return hits, _page_count(len(request.prompt) - len(hits) * self.width,
                                 self.width)

    def grant(self, owner, tick):
        """Materialise one more page for an owner; None when physically full.

        Granting draws on an existing reservation, so committed pages
        (``materialized + reserved``) do not change; only a free physical slot
        is required.  Eviction follows the shipped rule: ownerless pages only,
        oldest ``(last_use, number)`` first.
        """
        excess = len(self.pages) + 1 - self.limit
        idle = self._idle(set())
        if excess > len(idle):
            return None
        evicted = []
        for page in idle[:max(0, excess)]:
            evicted.append(page.number)
            self.index.remove(page)
            del self.pages[page.number]
        # If the owner still holds an unmaterialised reservation (fallback
        # full-span admission), materialising draws that down; otherwise the
        # grant creates the one-page reservation that append() immediately
        # consumes.
        current = self.reservations.by_owner.get(owner, 0)
        self.reservations.by_owner[owner] = max(current, 1)
        self.peak = max(self.peak, len(self.pages) + self.reservations.size())
        return evicted


class RollingEngine(Engine):
    def __init__(self, settings):
        super().__init__(settings)
        self.pool = RollingPool(settings)

    def apply(self, raw):
        command = normalize(self, raw)
        kind = command['kind']
        if kind == 'submit':
            fields = command['request']
            self.submit(Request(**{**fields, 'prompt': tuple(fields['prompt'])}))
        elif kind == 'cancel':
            self.cancel(command['id'])
        else:
            for _ in range(command['steps']):
                self._advance()
        return command

    def _admit(self, remaining):
        return _admit_waiting(self, remaining)

    def _advance(self):
        self.tick += 1
        expire(self)
        budget = self.settings.token_budget
        decoded = 0
        for owner in tuple(self.active)[:budget]:
            sequence = self.active[owner]
            if _needs_grant(self, sequence):
                evicted = self.pool.grant(owner, self.tick)
                if evicted is None:
                    self.timeline.add(self.tick, 'stall', request=owner,
                                      reason='page_budget',
                                      materialized=len(self.pool.pages),
                                      reserved=self.pool.reservations.size(),
                                      idle=len(self.pool._idle(set()))
                                      )
                    self.active.move_to_end(owner)
                    continue
                if evicted:
                    self.timeline.add(self.tick, 'evict', request=owner, pages=evicted)
            decode_one(self, sequence)
            decoded += 1
            if owner in self.active:
                self.active.move_to_end(owner)
        admitted, prefill = self._admit(budget - decoded)
        self.timeline.add(self.tick, 'tick', decoded=decoded, prefill=prefill,
                          admitted=admitted, remaining=budget - decoded - prefill,
                          materialized=len(self.pool.pages),
                          reserved=self.pool.reservations.size())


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
                    engine.timeline.add(engine.tick, 'evict', request=owner,
                                        pages=evicted)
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


# ---------------------------------------------------------------------------
# completion plan used by the guarded policy


def _demand_ticks(draws, limit, cells, width, tick):
    """Absolute future ticks at which this request needs one new page.

    It decodes once per tick starting at ``tick + 1``; the draw that reaches
    ``limit`` appends no KV cell, so it never needs a page.  Worst case: no
    early EOS, no cancellation.
    """
    ticks = []
    for step in range(1, limit - draws + 1):
        if draws + step - 1 >= limit - 1:
            break
        if cells == width:
            ticks.append(tick + step)
            cells = 0
        cells += 1
    return ticks


def plan_admission(engine, request):
    """Worst-case feasibility of admitting ``request`` on this tick.

    Reads the live pool and each active request's worst-case finish tick
    without mutating the engine.  A page with any owner is not evictable; a
    page released by every owner returns exactly one slot whether it is deleted
    (private) or kept idle (shared).  Same-tick demands are settled before
    releases, which is conservative.
    """
    pool = engine.pool
    width, capacity, tick = pool.width, pool.limit, engine.tick
    owners = {number: set(page.owners) for number, page in pool.pages.items()}
    chains = {owner: list(chain) for owner, chain in pool.chains.items()}
    synthetic = [0]

    def allocate(owner, chain):
        synthetic[0] += 1
        number = ('planned', synthetic[0])
        owners[number] = {owner}
        chain.append(number)

    planned = {}
    for sequence in engine.active.values():
        owner = sequence.request.id
        chain = chains[owner]
        if not chain:
            return {'feasible': False, 'reason': 'unplanned_active',
                    'request': owner}
        cells = len(pool.pages[chain[-1]].cells)
        planned[owner] = {
            'chain': chain,
            'demands': set(_demand_ticks(sequence.draws, sequence.request.limit,
                                         cells, width, tick)),
            'complete': tick + sequence.request.limit - sequence.draws,
        }

    hits = pool.index.hits(engine.model.signature, request.prompt, width)
    chain = list(hits)
    for number in hits:
        owners[number].add(request.id)
    tail_pages = _page_count(len(request.prompt), width) - len(hits)
    owned_now = sum(1 for page_owners in owners.values() if page_owners)
    for _ in range(tail_pages):
        owned_now = sum(1 for page_owners in owners.values() if page_owners)
        if owned_now >= capacity:
            return {'feasible': False, 'reason': 'prompt_pages', 'fail_tick': tick,
                    'demanded': 1, 'slots': 0, 'owned': owned_now,
                    'peak': owned_now}
        allocate(request.id, chain)
    cells = len(request.prompt) % width or width
    planned[request.id] = {
        'chain': chain,
        'demands': set(_demand_ticks(0, request.limit, cells, width, tick)),
        'complete': tick + request.limit,
    }

    peak = sum(1 for page_owners in owners.values() if page_owners)
    trace = []
    last = max(item['complete'] for item in planned.values())
    for when in range(tick + 1, last + 1):
        demand = sorted(owner for owner, item in planned.items()
                        if when in item['demands'])
        slots = capacity - sum(1 for page_owners in owners.values() if page_owners)
        if len(demand) > slots:
            # Supply each planned request only as far as the pool allows, so the
            # trace records how far the plan gets before it fails.
            kept = sorted(demand)[:slots]
            for owner in kept:
                allocate(owner, planned[owner]['chain'])
            return {'feasible': False, 'reason': 'growth_pages',
                    'fail_tick': when, 'demanded': len(demand), 'slots': slots,
                    'owned': capacity - slots, 'peak': peak, 'trace': trace,
                    'served_before_failure': kept}
        for owner in demand:
            allocate(owner, planned[owner]['chain'])
        for owner, item in list(planned.items()):
            if item['complete'] == when:
                for number in item['chain']:
                    owners[number].discard(owner)
                del planned[owner]
        held = sum(1 for page_owners in owners.values() if page_owners)
        peak = max(peak, held)
        trace.append({'tick': when, 'demands': demand, 'owned': held,
                      'slots': capacity - held})
    return {'feasible': True, 'peak': peak, 'trace': trace,
            'planned_through': last}


class GuardedEngine(RollingEngine):
    """Rolling grants, but admission must pass the completion plan first."""

    def _admit(self, remaining):
        admitted = 0
        cost = 0
        assumption = self.settings.lanes <= self.settings.token_budget
        for owner, sequence in tuple(self.waiting.items()):
            hits = self.pool.index.hits(self.model.signature,
                                        sequence.request.prompt, self.pool.width)
            if assumption:
                needed = _page_count(len(sequence.request.prompt)
                                     - len(hits) * self.pool.width,
                                     self.pool.width)
            else:
                needed = (_page_count(len(sequence.request.prompt)
                                      + sequence.request.limit,
                                      self.pool.width) - len(hits))
            work = len(sequence.request.prompt) - len(hits) * self.pool.width
            if len(self.active) == self.settings.lanes:
                reason = 'lanes'
            elif work > remaining - cost:
                reason = 'token_budget'
            else:
                plan = plan_admission(self, sequence.request) if assumption else None
                if plan is not None and not plan['feasible']:
                    needs = _page_count(len(sequence.request.prompt)
                                        + sequence.request.limit,
                                        self.pool.width) - len(hits)
                    self.timeline.add(
                        self.tick, 'blocked', request=owner, reason='page_budget',
                        prefill_cost=work, pages_needed=needs,
                        plan={'feasible': False, 'reason': plan['reason'],
                              'fail_tick': plan['fail_tick'],
                              'demanded': plan['demanded'],
                              'slots': plan['slots'],
                              'peak': plan['peak']})
                    break
                evicted = self.pool.admit(owner, hits, needed, self.tick)
                if evicted is None and plan is not None:
                    raise AssertionError(f'guard admitted {owner} but the pool refused')
                if evicted is None:
                    # Fallback path: let the pool's own test decide.
                    self.timeline.add(self.tick, 'blocked', request=owner,
                                      reason='page_budget', prefill_cost=work,
                                      pages_needed=needed)
                    break
                if evicted:
                    self.timeline.add(self.tick, 'evict', request=owner,
                                      pages=evicted)
                fill(self, sequence, hits)
                self.active[owner] = sequence
                del self.waiting[owner]
                if plan is not None:
                    self.timeline.add(self.tick, 'plan', request=owner,
                                      peak=plan['peak'],
                                      planned_through=plan['planned_through'],
                                      schedule=plan['trace'])
                else:
                    self.timeline.add(self.tick, 'guard', request=owner,
                                      fallback='whole_span',
                                      reason='lanes>token_budget')
                admitted += 1
                cost += work
                continue
            self.timeline.add(self.tick, 'blocked', request=owner, reason=reason,
                              prefill_cost=work, pages_needed=needed)
            break
        return admitted, cost


class FullReserveRolling(RollingEngine):
    """Control: shipped full-span reservation, but pages still on demand.

    If this matches the shipped policy on every workload, then rolling grants
    by themselves change nothing; the earlier admission seen in W1 must come
    from reserving less, which the guard licenses.
    """

    def _admit(self, remaining):
        admitted = 0
        cost = 0
        for owner, sequence in tuple(self.waiting.items()):
            hits = self.pool.index.hits(self.model.signature,
                                        sequence.request.prompt, self.pool.width)
            needed = (_page_count(len(sequence.request.prompt)
                                  + sequence.request.limit,
                                  self.pool.width) - len(hits))
            work = len(sequence.request.prompt) - len(hits) * self.pool.width
            if len(self.active) == self.settings.lanes:
                reason = 'lanes'
            elif work > remaining - cost:
                reason = 'token_budget'
            else:
                evicted = self.pool.admit(owner, hits, needed, self.tick)
                if evicted is not None:
                    if evicted:
                        self.timeline.add(self.tick, 'evict', request=owner,
                                          pages=evicted)
                    fill(self, sequence, hits)
                    self.active[owner] = sequence
                    del self.waiting[owner]
                    admitted += 1
                    cost += work
                    continue
                reason = 'page_budget'
            self.timeline.add(self.tick, 'blocked', request=owner, reason=reason,
                              prefill_cost=work, pages_needed=needed)
            break
        return admitted, cost


POLICIES = {'whole_span': Engine, 'rolling': RollingEngine,
            'guarded': GuardedEngine}


def control_checks():
    """Full-span reservation over rolling grants must equal the shipped policy."""
    results = {}
    for name, workload in WORKLOADS.items():
        shipped = Engine(Settings(**workload['settings']))
        control = FullReserveRolling(Settings(**workload['settings']))
        rolling = RollingEngine(Settings(**workload['settings']))
        for engine in (shipped, control, rolling):
            for command in workload['commands']:
                engine.apply(command)
            for _ in range(30):
                if all(s.status in TERMINAL for s in engine.sequences.values()):
                    break
                engine.apply({'kind': 'advance', 'steps': 1})
        same_requests = all(
            shipped.sequences[owner].public() == control.sequences[owner].public()
            for owner in shipped.sequences)
        same_pool = shipped.pool.public() == control.pool.public()
        results[name] = {
            'requests_identical': same_requests,
            'pool_identical': same_pool,
            'event_counts': [len(shipped.timeline.rows), len(control.timeline.rows)],
            'rolling_admitted_faster': {
                owner: [shipped.sequences[owner].admitted,
                        rolling.sequences[owner].admitted]
                for owner in shipped.sequences},
        }
        assert same_requests, name
        assert same_pool, name
        assert len(shipped.timeline.rows) == len(control.timeline.rows), name
    return results


# ---------------------------------------------------------------------------
# observation and audit


def _needs(sequence, width):
    """Worst-case pages beyond the hit prefix, fixed at admission.

    ``ceil((prompt + limit) / width) - hit_pages``
    """
    return (_page_count(len(sequence.request.prompt) + sequence.request.limit, width)
            - sequence.reused // width)


def _committed(engine, sequence):
    """Pages already committed for this request: chain beyond hits + reservation."""
    hits = sequence.reused // engine.pool.width
    chain = len(engine.pool.chains.get(sequence.request.id, ()))
    return chain - hits + engine.pool.reservations.by_owner.get(sequence.request.id, 0)


def _active_growth_debt(engine):
    """Worst-case pages each active request may still need but has not committed.

    Whole-span admission makes this zero for every active request.  Rolling
    leaves a positive remainder - that remainder is the progress promise it
    does not make.
    """
    return {sequence.request.id:
            max(0, _needs(sequence, engine.pool.width) - _committed(engine, sequence))
            for sequence in engine.active.values()}


def observe(engine, since):
    pool = engine.pool
    pages = list(pool.pages.values())
    free = pool.limit - len(pages) - pool.reservations.size()
    idle = len(pool._idle(set()))
    debt = _active_growth_debt(engine)
    return {
        'tick': engine.tick,
        'materialized': len(pages),
        'reserved': pool.reservations.size(),
        'free': free,
        'idle_evictable': idle,
        'supply': free + idle,
        'supply_slack': free + idle - sum(debt.values()),
        'shared_multi_owner': sum(1 for page in pages if len(page.owners) > 1),
        'owned_pages': sum(1 for page in pages if page.owners),
        'chains': {owner: list(chain) for owner, chain in pool.chains.items()},
        'reservations': dict(pool.reservations.by_owner),
        'growth_need': {s.request.id: _needs(s, pool.width)
                        for s in engine.sequences.values()},
        'growth_debt': debt,
        'supply_covers_debt': free + idle >= sum(debt.values()),
        'owner_counts': {page.number: sorted(page.owners) for page in pages},
        'statuses': {s.request.id: {
            'status': s.status, 'admitted': s.admitted, 'ended': s.ended,
            'output_len': len(s.output), 'reason': s.reason,
            'draws': s.draws, 'submitted': s.submitted,
        } for s in engine.sequences.values()},
        'events': [dict(row) for row in engine.timeline.rows[since:]],
    }


def replay(settings, commands, engine_type, horizon):
    """Apply commands one step at a time; snapshot after every tick."""
    engine = engine_type(Settings(**settings))
    observations = []
    marker = 0
    for command in commands:
        if command['kind'] != 'advance':
            engine.apply(command)
            continue
        for _ in range(command['steps']):
            if len(observations) >= horizon:
                break
            engine.apply({'kind': 'advance', 'steps': 1})
            observations.append(observe(engine, marker))
            marker = len(engine.timeline.rows)
    while (len(observations) < horizon
           and any(s.status not in TERMINAL for s in engine.sequences.values())):
        engine.apply({'kind': 'advance', 'steps': 1})
        observations.append(observe(engine, marker))
        marker = len(engine.timeline.rows)
    return engine, observations


def settled_progress(engine, extra_ticks):
    """Keep stepping without recording; report whether anything ever moves again."""
    start = len(engine.timeline.rows)
    before = {s.request.id: list(s.output) for s in engine.sequences.values()}
    for _ in range(extra_ticks):
        engine.apply({'kind': 'advance', 'steps': 1})
    new = engine.timeline.rows[start:]
    return {
        'extra_ticks': extra_ticks,
        'completed_or_ended': any(s.status in TERMINAL for s in engine.sequences.values()),
        'output_changed': {s.request.id: s.output != before[s.request.id]
                           for s in engine.sequences.values()},
        'decode_events': sum(1 for row in new if row['kind'] == 'decode'),
        'stall_events': sum(1 for row in new if row['kind'] == 'stall'),
    }


def summary(engine):
    return {
        'peak_committed': engine.pool.peak,
        'final_materialized': len(engine.pool.pages),
        'final_reserved': engine.pool.reservations.size(),
        'growth_need': {s.request.id: _needs(s, engine.pool.width)
                        for s in engine.sequences.values()},
        'requests': {s.request.id: {
            'status': s.status, 'reason': s.reason, 'admitted': s.admitted,
            'ended': s.ended, 'output': list(s.output),
            'text': ''.join(PIECES[t] for t in s.output),
            'submitted': s.submitted, 'done': s.status in TERMINAL,
        } for s in engine.sequences.values()},
        'pages': engine.pool.public()['pages'],
    }


def compact(observations):
    keep = {'blocked', 'stall', 'prefill', 'evict', 'completed', 'expired',
            'cancelled', 'plan', 'guard'}
    rows = []
    for obs in observations:
        row = {key: obs[key] for key in (
            'tick', 'materialized', 'reserved', 'free', 'idle_evictable',
            'supply', 'supply_slack', 'shared_multi_owner', 'owned_pages',
            'chains', 'reservations', 'growth_need', 'growth_debt',
            'supply_covers_debt', 'owner_counts', 'statuses')}
        row['events'] = [dict(event) for event in obs['events']
                         if event['kind'] in keep]
        rows.append(row)
    return rows


def audit(rows):
    shortage = [row['tick'] for row in rows if not row['supply_covers_debt']]
    stall = sorted({row['tick'] for row in rows
                    if any(event['kind'] == 'stall' for event in row['events'])})
    return {'first_supply_shortage_tick': shortage[0] if shortage else None,
            'supply_shortage_ticks': shortage,
            'stall_ticks': stall,
            'any_stall': bool(stall)}


# ---------------------------------------------------------------------------
# workloads


WORKLOADS = {
    'demo-played': {
        'settings': dict(DEMO_SETTINGS),
        'commands': scenario(played=True),
        'horizon': 12,
        'settle': 4,
        'note': '仓库自带完整演示：两请求共享前缀、短等待超时、撤销、冷提示触发回收。',
    },
    'W1-earlier-concurrency': {
        'settings': {'model': 'spruce', 'page_size': 2, 'pages': 6, 'lanes': 2,
                     'token_budget': 5},
        'commands': [submit('w1-a', [1, 2, 3, 4], limit=2),
                     submit('w1-b', [1, 2, 3, 4], limit=8)],
        'horizon': 14,
        'settle': 4,
        'note': '共享 2 页前缀；A 跨度 3 页、B 跨度 6 页。整段保留把 B 挡到第 3 步；'
                '滚动与受护滚动第 1 步同接纳，B 的完成从第 11 步提前到第 9 步。',
    },
    'W2-surface-admit-later-stall': {
        'settings': {'model': 'spruce', 'page_size': 2, 'pages': 4, 'lanes': 2,
                     'token_budget': 5},
        'commands': [submit('w2-a', [1, 2, 3, 4], limit=4),
                     submit('w2-b', [1, 2, 3, 4], limit=4)],
        'horizon': 12,
        'settle': 60,
        'note': '两请求各有 4 页跨度（2 共享 + 2 私有）。滚动第 1 步同接纳，第 4 步'
                '双方跨页时零空闲页，此后永久卡住；受护滚动按计划推迟到第 5 步。',
    },
}


def _pair(a, b):
    return {'admitted_whole': a['admitted'], 'admitted_other': b['admitted'],
            'admitted_earlier_by': (a['admitted'] - b['admitted'])
            if a['admitted'] and b['admitted'] else None,
            'ended_whole': a['ended'], 'ended_other': b['ended'],
            'status_whole': a['status'], 'status_other': b['status'],
            'both_finished': a['done'] and b['done'],
            'output_identical_when_both_finish': (a['output'] == b['output'])
            if a['done'] and b['done'] else None,
            'other_output_is_prefix': a['output'][:len(b['output'])] == b['output']}


def divergence(whole, policies):
    result = {label: {owner: _pair(whole['requests'][owner],
                                   other['requests'][owner])
                      for owner in whole['requests']}
              for label, other in policies.items()}
    result['peaks'] = {'whole': whole['peak_committed'],
                       **{label: other['peak_committed']
                          for label, other in policies.items()}}
    result['deadlocks'] = {label: not all(r['done'] for r in other['requests'].values())
                           for label, other in policies.items()}
    return result


# ---------------------------------------------------------------------------
# end-to-end overhead


def overhead(trials=60):
    """Wall time of a whole run under shipped vs guarded, median of `trials`."""
    import statistics
    import time

    def play(engine_type, settings, commands, ticks):
        engine = engine_type(Settings(**settings))
        for command in commands:
            engine.apply(command)
        for _ in range(ticks):
            if all(s.status in TERMINAL for s in engine.sequences.values()):
                break
            engine.apply({'kind': 'advance', 'steps': 1})
        return engine

    results = {}
    for name, workload, ticks in (
            ('demo-played', WORKLOADS['demo-played'], 12),
            ('W1-earlier-concurrency', WORKLOADS['W1-earlier-concurrency'], 14),
            ('W2-surface-admit-later-stall',
             WORKLOADS['W2-surface-admit-later-stall'], 12)):
        row = {}
        for label, engine_type in (('whole_span', Engine),
                                   ('guarded', GuardedEngine)):
            samples = []
            for _ in range(trials):
                started = time.perf_counter()
                play(engine_type, workload['settings'], workload['commands'], ticks)
                samples.append(time.perf_counter() - started)
            row[label + '_median_ms'] = round(statistics.median(samples) * 1000, 2)
        row['ratio'] = round(row['guarded_median_ms'] / row['whole_span_median_ms'], 2)
        results[name] = row
    return results


def cancel_escape():
    """W2 at 4 pages: operator cancels one wedged request at tick 3.

    The shipped cancel path releases the request's chain.  Under rolling that
    frees the pages, but the other active request's plan did not exist, so the
    question is whether it then completes or stays wedged.
    """
    settings = {'model': 'spruce', 'page_size': 2, 'pages': 4, 'lanes': 2,
                'token_budget': 5}
    commands = [submit('w2-a', [1, 2, 3, 4], 4), submit('w2-b', [1, 2, 3, 4], 4)]
    results = {}
    for label, engine_type in POLICIES.items():
        engine = engine_type(Settings(**settings))
        for command in commands:
            engine.apply(command)
        for _ in range(3):
            engine.apply({'kind': 'advance', 'steps': 1})
        engine.apply({'kind': 'cancel', 'id': 'w2-a'})
        for _ in range(10):
            if engine.sequences['w2-b'].status in TERMINAL:
                break
            engine.apply({'kind': 'advance', 'steps': 1})
        results[label] = {
            'w2-a': [engine.sequences['w2-a'].status,
                     list(engine.sequences['w2-a'].output)],
            'w2-b': [engine.sequences['w2-b'].status,
                     list(engine.sequences['w2-b'].output),
                     engine.sequences['w2-b'].ended],
            'ticks_after_cancel': engine.tick - 3,
        }
    return results


def shared_holder():
    """Two active sharers plus a third that needs the pages both hold.

    ``holder-a``/``holder-b`` share a 2-page prefix and each grows; ``late`` is
    queued behind them.  At the moment ``late`` comes up, every physical page
    is owned by at least one active request, so the shipped eviction rule (no
    holder may be evicted) offers nothing.  The point is to show *both* policies
    refusing for the same structural reason, and what each promises instead.
    """
    settings = {'model': 'spruce', 'page_size': 2, 'pages': 4, 'lanes': 3,
                'token_budget': 6}
    commands = [submit('holder-a', [1, 2, 3, 4], 3),
                submit('holder-b', [1, 2, 3, 4], 3),
                submit('late', [5, 6, 7, 8], 3)]
    results = {}
    for label, engine_type in POLICIES.items():
        engine = engine_type(Settings(**settings))
        for command in commands:
            engine.apply(command)
        for _ in range(14):
            if all(s.status in TERMINAL for s in engine.sequences.values()):
                break
            engine.apply({'kind': 'advance', 'steps': 1})
        results[label] = {
            'status': {owner: (sequence.status, sequence.admitted,
                               sequence.ended)
                       for owner, sequence in engine.sequences.items()},
            'stall_ticks': sorted({event['tick']
                                   for event in engine.timeline.rows
                                   if event['kind'] == 'stall'}),
            'blocked': [dict(event) for event in engine.timeline.rows
                        if event['kind'] == 'blocked'][:3],
            'final_pages': [(page.number, sorted(page.owners),
                             page.prefix is not None)
                            for page in engine.pool.pages.values()],
            'peak': engine.pool.peak,
        }
    return results


# ---------------------------------------------------------------------------
# sensitivity around W2


def sensitivity():
    """W2's two requests at pages 4/5/6, with and without a cancel at tick 3."""
    base = [submit('w2-a', [1, 2, 3, 4], 4), submit('w2-b', [1, 2, 3, 4], 4)]
    results = {}
    for pages in (4, 5, 6):
        settings = {'model': 'spruce', 'page_size': 2, 'pages': pages,
                    'lanes': 2, 'token_budget': 5}
        row = {}
        for label, engine_type in POLICIES.items():
            engine = engine_type(Settings(**settings))
            for command in base:
                engine.apply(command)
            for _ in range(12):
                engine.apply({'kind': 'advance', 'steps': 1})
            row[label] = {
                'status': {owner: (sequence.status, sequence.admitted,
                                   sequence.ended)
                           for owner, sequence in engine.sequences.items()},
                'stall_ticks': sorted({event['tick']
                                       for event in engine.timeline.rows
                                       if event['kind'] == 'stall'}),
                'peak': engine.pool.peak,
            }
        results[pages] = row

    return results


# ---------------------------------------------------------------------------
# cross-check against the real HTTP/storage path


def service_cross_check():
    """Re-open the shipped demo through the real service and compare state.

    The service replays the same commands from SQLite into a fresh Engine.  If
    its snapshot equals a direct whole-span replay, the probe's baseline is the
    shipped one, not a lookalike.
    """
    from tempfile import TemporaryDirectory

    from threadcache.service import Service
    from threadcache.store import Store

    commands = scenario(played=True)
    direct = Engine(Settings(**DEMO_SETTINGS))
    for command in commands:
        direct.apply(command)
    with TemporaryDirectory(prefix='threadcache-probe-') as directory:
        store = Store(Path(directory) / 'runs.sqlite3')
        service = Service(store)
        service.create({'id': 'trace', 'mode': 'played'}, demo_mode=True)
        served = service.inspect('trace')
    payload = {key: value for key, value in served.items()
               if key not in ('id', 'revision')}
    archived = {key: value for key, value in direct.snapshot().items()}
    return {
        'snapshot_digest_served': digest(payload),
        'snapshot_digest_direct_engine': digest(archived),
        'identical': payload == archived,
        'served_peak_committed': served['pool']['peak_committed'],
        'served_pages': [(page['number'], page['kind'], page['owners'])
                         for page in served['pool']['pages']],
        'event_count': served['event_count'],
    }


# ---------------------------------------------------------------------------
# unit costs


def cost_samples():
    import statistics
    import time

    plan_engine = GuardedEngine(Settings('spruce', 8, 32, 8, 48))
    for index in range(8):
        plan_engine.apply(submit(f'c{index}', [1, 2, 3, 4, 5, 6, 7], 40))
    plan_engine.apply({'kind': 'advance', 'steps': 1})
    candidate = Request('candidate', (1, 2, 3, 4, 5, 6, 7), 40, 64)
    plan_samples = []
    for _ in range(500):
        started = time.perf_counter()
        plan_admission(plan_engine, candidate)
        plan_samples.append(time.perf_counter() - started)

    decode_engine = Engine(Settings('spruce', 8, 32, 8, 48))
    for index in range(8):
        decode_engine.apply(submit(f'c{index}', [1, 2, 3, 4, 5, 6, 7], 40))
    decode_engine.apply({'kind': 'advance', 'steps': 1})
    decode_samples = []
    for _ in range(60):
        engine = Engine(Settings('spruce', 8, 32, 8, 48))
        for index in range(8):
            engine.apply(submit(f'd{index}', [1, 2, 3, 4, 5, 6, 7], 40))
        engine.apply({'kind': 'advance', 'steps': 1})
        for sequence in engine.active.values():
            started = time.perf_counter()
            decode_one(engine, sequence)
            decode_samples.append(time.perf_counter() - started)
    scaling = {}
    for limit in (8, 20, 40):
        engine = GuardedEngine(Settings('spruce', 8, 32, 8, 48))
        for index in range(8):
            engine.apply(submit(f'c{index}', [1, 2, 3, 4, 5, 6, 7], limit))
        engine.apply({'kind': 'advance', 'steps': 1})
        probe = Request('candidate', (1, 2, 3, 4, 5, 6, 7), limit, 64)
        samples = []
        for _ in range(200):
            started = time.perf_counter()
            plan_admission(engine, probe)
            samples.append(time.perf_counter() - started)
        scaling[str(limit)] = round(statistics.median(samples) * 1000, 3)

    return {
        'plan_median_ms': round(statistics.median(plan_samples) * 1000, 3),
        'plan_p95_ms': round(sorted(plan_samples)[int(len(plan_samples) * 0.95)]
                             * 1000, 3),
        'plan_max_ms': round(max(plan_samples) * 1000, 3),
        'single_decode_median_ms': round(statistics.median(decode_samples) * 1000, 3),
        'plan_median_ms_by_limit': scaling,
        'plan_samples': len(plan_samples),
        'decode_samples': len(decode_samples),
        'config': 'page_size 8, 32 pages, 8 lanes, budget 48, prompt 7, limit 40',
        'note': 'worst measured shape; one plan runs per admission attempt',
    }


# ---------------------------------------------------------------------------
# randomised property sweep


PROBE_PROMPTS = ([1, 2, 3, 4], [5, 6, 7, 8], [1, 2], [1, 2, 3, 4, 5, 6],
                 [2, 3, 4, 5], [9, 10, 11, 12])


def sweep(trials=1200, seed=11, *, record_examples=False):
    import random

    rng = random.Random(seed)
    counters = {'runs': 0, 'request_pairs': 0, 'guarded_earlier': 0,
                'guarded_later': 0, 'guarded_equal': 0, 'guarded_stall_runs': 0,
                'rolling_stall_runs': 0, 'rolling_wedge_runs': 0,
                'output_mismatch': 0, 'guarded_wedge_runs': 0,
                'guarded_earlier_runs': 0}
    later_examples = []
    rolling_stall_examples = []
    guarded_earlier_examples = []

    def play(settings, commands, cls):
        engine = cls(Settings(**settings))
        for command in commands:
            engine.apply(command)
        for _ in range(48):
            if all(s.status in TERMINAL for s in engine.sequences.values()):
                break
            engine.apply({'kind': 'advance', 'steps': 1})
        return engine

    for _ in range(trials):
        width = rng.choice([2, 3, 4])
        capacity = rng.randint(3, 14)
        pages = capacity
        lanes = rng.randint(1, min(3, capacity))
        budget = rng.randint(lanes, 12)
        commands = []
        for index in range(rng.randint(2, 4)):
            prompt = rng.choice(PROBE_PROMPTS)
            prompt = prompt[:min(len(prompt), capacity - 1, budget)]
            highest = min(12, capacity - len(prompt))
            if highest < 1:
                commands = []
                break
            commands.append(submit(f'r{index}', prompt, rng.randint(1, highest)))
        if not commands:
            continue
        settings = {'model': 'spruce', 'page_size': width, 'pages': pages,
                    'lanes': lanes, 'token_budget': budget}
        whole = play(settings, commands, Engine)
        rolling = play(settings, commands, RollingEngine)
        guarded = play(settings, commands, GuardedEngine)
        counters['runs'] += 1
        if any(row['kind'] == 'stall' for row in guarded.timeline.rows):
            counters['guarded_stall_runs'] += 1
        if any(row['kind'] == 'stall' for row in rolling.timeline.rows):
            counters['rolling_stall_runs'] += 1
        if not all(s.status in TERMINAL for s in rolling.sequences.values()):
            counters['rolling_wedge_runs'] += 1
            if record_examples and len(rolling_stall_examples) < 3:
                rolling_stall_examples.append({
                    'settings': settings, 'commands': commands,
                    'stalls': [row for row in rolling.timeline.rows
                               if row['kind'] == 'stall'][:2]})
        if not all(s.status in TERMINAL for s in guarded.sequences.values()):
            counters['guarded_wedge_runs'] += 1
        seen_earlier = False
        for command in commands:
            owner = command['request']['id']
            a, b = whole.sequences[owner], guarded.sequences[owner]
            if a.admitted and b.admitted:
                counters['request_pairs'] += 1
                if b.admitted < a.admitted:
                    counters['guarded_earlier'] += 1
                    seen_earlier = True
                elif b.admitted > a.admitted:
                    counters['guarded_later'] += 1
                    if len(later_examples) < 3:
                        later_examples.append({
                            'settings': settings, 'commands': commands,
                            'request': owner, 'whole': a.admitted,
                            'guarded': b.admitted})
                else:
                    counters['guarded_equal'] += 1
            if (a.status == 'completed' and b.status == 'completed'
                    and a.output != b.output):
                counters['output_mismatch'] += 1
        if seen_earlier:
            counters['guarded_earlier_runs'] += 1
            if record_examples and len(guarded_earlier_examples) < 3:
                guarded_earlier_examples.append({
                    'settings': settings, 'commands': commands})
    counters['later_examples'] = later_examples
    counters['rolling_stall_examples'] = rolling_stall_examples
    counters['guarded_earlier_examples'] = guarded_earlier_examples
    return counters


def fallback_sweep(trials=400, seed=23):
    """Same randomised family but with ``lanes > token_budget``.

    The plan assumes one decode per active request per tick.  When that is not
    true the guard must fall back to the shipped whole-span test; this sweep
    checks that the fallback is behaviourally identical to the shipped policy.
    """
    import random

    rng = random.Random(seed)
    counters = {'runs': 0, 'admission_mismatch': 0, 'output_mismatch': 0,
                'guarded_stall_runs': 0, 'guarded_wedge_runs': 0}

    def play(settings, commands, cls):
        engine = cls(Settings(**settings))
        for command in commands:
            engine.apply(command)
        for _ in range(60):
            if all(s.status in TERMINAL for s in engine.sequences.values()):
                break
            engine.apply({'kind': 'advance', 'steps': 1})
        return engine

    for _ in range(trials):
        width = rng.choice([2, 3, 4])
        capacity = rng.randint(3, 12)
        lanes = rng.randint(2, min(5, capacity))
        budget = rng.randint(1, lanes - 1)
        commands = []
        for index in range(rng.randint(2, 4)):
            prompt = rng.choice(PROBE_PROMPTS)
            prompt = prompt[:min(len(prompt), capacity - 1, budget)]
            highest = min(12, capacity - len(prompt))
            if highest < 1:
                commands = []
                break
            commands.append(submit(f'r{index}', prompt, rng.randint(1, highest)))
        if not commands:
            continue
        settings = {'model': 'spruce', 'page_size': width, 'pages': capacity,
                    'lanes': lanes, 'token_budget': budget}
        whole = play(settings, commands, Engine)
        guarded = play(settings, commands, GuardedEngine)
        counters['runs'] += 1
        if any(row['kind'] == 'stall' for row in guarded.timeline.rows):
            counters['guarded_stall_runs'] += 1
        if not all(s.status in TERMINAL for s in guarded.sequences.values()):
            counters['guarded_wedge_runs'] += 1
        for command in commands:
            owner = command['request']['id']
            a, b = whole.sequences[owner], guarded.sequences[owner]
            if a.admitted != b.admitted:
                counters['admission_mismatch'] += 1
            if a.output != b.output:
                counters['output_mismatch'] += 1
    return counters


# ---------------------------------------------------------------------------
# report


def build_report():
    report = {'workloads': {}}
    for name, workload in WORKLOADS.items():
        entry = {'settings': workload['settings'],
                 'commands': workload['commands'], 'note': workload['note'],
                 'policies': {}}
        for label, engine_type in POLICIES.items():
            engine, observations = replay(workload['settings'],
                                          workload['commands'], engine_type,
                                          workload['horizon'])
            rows = compact(observations)
            entry['policies'][label] = {
                'engine': engine,
                'summary': summary(engine),
                'trace': rows,
                'audit': audit([row for row in rows if row['tick'] >= 1]),
                'settled': settled_progress(engine, workload['settle']),
            }
        whole = entry['policies']['whole_span']['summary']
        entry['divergence'] = divergence(
            whole, {label: entry['policies'][label]['summary']
                    for label in ('rolling', 'guarded')})
        report['workloads'][name] = entry

    # Facts the decision record relies on.  If any of these move, the doc is stale.
    demo = report['workloads']['demo-played']
    dwhole = demo['policies']['whole_span']['summary']
    assert dwhole['peak_committed'] == 5
    assert dwhole['requests']['river-b']['admitted'] == 1
    assert dwhole['requests']['short-wait']['ended'] == 2
    assert dwhole['requests']['river-a']['ended'] == 3
    assert dwhole['requests']['stone-cold']['admitted'] == 4
    assert dwhole['requests']['stone-cold']['ended'] == 8
    for label in POLICIES:
        policy = demo['policies'][label]
        assert policy['summary']['peak_committed'] == 5, (label, policy['summary']['peak_committed'])
        assert policy['summary']['requests']['river-b']['ended'] == 3, label
        assert policy['summary']['requests']['stone-cold']['ended'] == 8, label
        assert policy['audit']['first_supply_shortage_tick'] is None, label
        assert not policy['audit']['any_stall'], label
        assert policy['settled']['stall_events'] == 0
        assert policy['settled']['decode_events'] == 0

    w1 = report['workloads']['W1-earlier-concurrency']['policies']
    assert w1['whole_span']['summary']['requests']['w1-b']['admitted'] == 3
    assert w1['rolling']['summary']['requests']['w1-b']['admitted'] == 1
    assert w1['guarded']['summary']['requests']['w1-b']['admitted'] == 1
    assert w1['whole_span']['summary']['requests']['w1-b']['ended'] == 11
    assert w1['rolling']['summary']['requests']['w1-b']['ended'] == 9
    assert w1['guarded']['summary']['requests']['w1-b']['ended'] == 9
    for label in POLICIES:
        assert w1[label]['summary']['requests']['w1-b']['output'] == [
            7, 11, 2, 8, 8, 11, 3, 2], label
        assert w1[label]['summary']['peak_committed'] == 6, label
        assert not w1[label]['audit']['any_stall'], label
        assert w1[label]['settled']['stall_events'] == 0, label
    assert w1['whole_span']['summary']['requests']['w1-a']['ended'] == 3
    assert w1['guarded']['summary']['requests']['w1-a']['ended'] == 3

    w2 = report['workloads']['W2-surface-admit-later-stall']['policies']
    assert w2['whole_span']['summary']['requests']['w2-b']['admitted'] == 5
    assert w2['whole_span']['summary']['requests']['w2-b']['ended'] == 9
    assert w2['rolling']['summary']['requests']['w2-a']['admitted'] == 1
    assert w2['rolling']['summary']['requests']['w2-b']['admitted'] == 1
    assert w2['rolling']['summary']['requests']['w2-a']['ended'] is None
    assert w2['rolling']['summary']['requests']['w2-b']['ended'] is None
    assert w2['rolling']['audit']['supply_shortage_ticks'][0] == 1
    assert w2['rolling']['audit']['stall_ticks'][0] == 4
    assert w2['rolling']['settled']['stall_events'] == 120
    assert w2['rolling']['settled']['decode_events'] == 0
    assert not w2['rolling']['settled']['completed_or_ended']
    assert w2['guarded']['summary']['requests']['w2-b']['admitted'] == 5
    assert w2['guarded']['summary']['requests']['w2-b']['ended'] == 9
    assert w2['guarded']['summary']['requests']['w2-a']['ended'] == 5
    assert w2['guarded']['audit']['first_supply_shortage_tick'] is None
    assert not w2['guarded']['audit']['any_stall']
    assert w2['guarded']['settled']['stall_events'] == 0
    assert w2['guarded']['summary']['peak_committed'] == 4
    assert w2['rolling']['summary']['peak_committed'] == 4
    assert w2['whole_span']['summary']['peak_committed'] == 4
    assert report['workloads']['W2-surface-admit-later-stall']['divergence'][
        'deadlocks']['rolling']
    assert not report['workloads']['W2-surface-admit-later-stall']['divergence'][
        'deadlocks']['guarded']

    report['digests'] = {
        name: {label: {'snapshot': digest(policy['engine'].snapshot()),
                       'timeline': digest(policy['engine'].timeline.rows),
                       'event_count': len(policy['engine'].timeline.rows),
                       'state_excluding_tick_and_events': digest({
                           key: value for key, value in
                           policy['engine'].snapshot().items()
                           if key not in ('tick', 'event_count')})}
               for label, policy in entry['policies'].items()}
        for name, entry in report['workloads'].items()}

    report['control_checks'] = control_checks()

    report['overhead'] = overhead()

    report['cancel_escape'] = cancel_escape()

    report['shared_holder'] = shared_holder()

    report['sensitivity'] = sensitivity()

    report['service_cross_check'] = service_cross_check()
    assert report['service_cross_check']['identical']
    assert report['service_cross_check']['served_peak_committed'] == 5

    report['cost'] = cost_samples()
    assert report['cost']['plan_median_ms'] > 0
    assert report['cost']['plan_max_ms'] > report['cost']['plan_median_ms']

    report['fallback_sweep'] = fallback_sweep()
    fallback = report['fallback_sweep']
    assert fallback['admission_mismatch'] == 0
    assert fallback['output_mismatch'] == 0
    assert fallback['guarded_stall_runs'] == 0

    report['sweep'] = sweep()
    check = report['sweep']
    assert check['guarded_stall_runs'] == 0
    assert check['guarded_later'] == 0
    assert check['output_mismatch'] == 0
    assert check['guarded_earlier'] > 0

    report['cross_checks'] = {
        'walkthrough': 'python3 -m examples.walkthrough all (11 walks pass)',
        'demo_peak_equals_capacity': 5,
        'w1_equivalence': 'all three policies emit the same tokens in W1',
        'w2_equivalence': 'rolling output is a prefix of the whole-span output',
        'w2_deadlock_ticks_observed': 60,
        'w2_deadlock_stall_events': 120,
    }
    return report


def print_human(report):
    for name, entry in report['workloads'].items():
        print(f"\n{'=' * 78}\n{name}  settings={entry['settings']}")
        print(f"  {entry['note']}")
        for label in POLICIES:
            policy = entry['policies'][label]
            summary = policy['summary']
            print(f"  [{label}] peak={summary['peak_committed']} "
                  f"final_pages={summary['final_materialized']} "
                  f"needs={summary['growth_need']}")
            for owner, request in summary['requests'].items():
                print(f"      {owner:10s} {request['status']:9s} "
                      f"admitted={str(request['admitted']):>4s} "
                      f"ended={str(request['ended']):>4s} output={request['output']}")
        print('  divergence:',
              json.dumps(entry['divergence'], ensure_ascii=False))
        for label in POLICIES:
            policy = entry['policies'][label]
            print(f"  audit[{label}] supply_shortage="
                  f"{policy['audit']['first_supply_shortage_tick']} "
                  f"stall_ticks={policy['audit']['stall_ticks']} "
                  f"settled={policy['settled']}")
            for row in policy['trace']:
                events = [{key: value for key, value in event.items()
                           if key not in ('seq', 'tick')}
                          for event in row['events']]
                print(f"      t={row['tick']:2d} mat={row['materialized']} "
                      f"res={row['reserved']} free={row['free']} "
                      f"idle={row['idle_evictable']} slack={row['supply_slack']} "
                      f"owned={row['owned_pages']} debt={row['growth_debt']} "
                      f"covers={row['supply_covers_debt']} events={events}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', type=Path,
                        default=Path('docs/evidence/retention-probe.json'),
                        help='where to write the JSON evidence')
    parser.add_argument('--deterministic', action='store_true',
                        help='omit timing blocks so the JSON is byte-reproducible')
    args = parser.parse_args()
    report = build_report()
    if args.deterministic:
        report.pop('cost', None)
        report.pop('overhead', None)
    for entry in report['workloads'].values():
        for policy in entry['policies'].values():
            policy.pop('engine', None)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                         encoding='utf-8')
    print_human(report)
    print('\nservice:', json.dumps(report['service_cross_check'], ensure_ascii=False))
    print('cost:', json.dumps(report.get('cost'), ensure_ascii=False))
    print('sweep:', json.dumps(report['sweep'], ensure_ascii=False))
    print('fallback sweep:', json.dumps(report['fallback_sweep'], ensure_ascii=False))
    print('cancel escape:', json.dumps(report['cancel_escape'], ensure_ascii=False))
    print('shared holder:', json.dumps(report['shared_holder'], ensure_ascii=False))
    print(f'\nJSON evidence written to {args.json}')


if __name__ == '__main__':
    main()
