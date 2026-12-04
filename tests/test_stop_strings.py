"""终止串最长匹配闸门与 HTTP/档案重放契约的自动化核对。

运行：``python3 -m unittest discover -s tests -v``
（项目主验证仍是 ``python3 -m examples.stopstrings`` 的逐步走查。）
"""

import unittest

from threadcache.faults import Problem
from threadcache.stops import StopGate, parse_stop_strings
from threadcache.words import PIECES

from examples.client import running
from examples.stopstrings import run_all


class StopParsingTests(unittest.TestCase):
    def test_chinese_strings_and_dedup(self):
        self.assertEqual(parse_stop_strings(['林桥', '林桥。', '林桥']),
                         ('林桥', '林桥。'))
        self.assertEqual(parse_stop_strings('林桥'), ('林桥',))
        self.assertEqual(parse_stop_strings([]), ())
        self.assertEqual(parse_stop_strings(None), ())

    def test_token_id_forms(self):
        self.assertEqual(parse_stop_strings([1, 2]), ('林桥',))
        self.assertEqual(parse_stop_strings([[1, 2], [1, 2, 14]]),
                         ('林桥', '林桥。'))

    def test_unknown_character_rejected(self):
        with self.assertRaises(Problem) as ctx:
            parse_stop_strings(['林桥', 'ABC'])
        self.assertEqual(ctx.exception.code, 'stop_string')

    def test_bad_token_ids_rejected(self):
        with self.assertRaises(Problem):
            parse_stop_strings([[1, 99]])


class GateLongestMatchTests(unittest.TestCase):
    def setUp(self):
        self.gate = StopGate(['林桥', '林桥。'])

    def feed(self, tokens):
        decisions = []
        for token in tokens:
            decision = self.gate.feed(token)
            decisions.append(decision)
        return decisions

    def test_long_match_waits_then_completes(self):
        d1 = self.gate.feed(1)
        self.assertEqual(d1.action, 'continue')
        self.assertEqual(d1.events[0][0], 'stop_candidate')
        self.assertEqual(self.gate.held, [1])
        d2 = self.gate.feed(2)
        self.assertEqual(d2.events[0][0], 'stop_wait')
        self.assertTrue(self.gate.waiting)
        self.assertEqual(self.gate.held, [1, 2])
        d3 = self.gate.feed(14)
        self.assertEqual(d3.action, 'hit')
        self.assertEqual(d3.hit.string, '林桥。')
        self.assertEqual(d3.hit.resolution, 'long')
        self.assertEqual(d3.hit.tokens, (1, 2, 14))
        self.assertEqual(self.gate.held, [])

    def test_short_fallback_with_lookahead(self):
        self.gate.feed(1)
        wait = self.gate.feed(2)
        self.assertEqual(wait.events[0][0], 'stop_wait')
        broken = self.gate.feed(3)  # 钟，接不上「。」
        self.assertEqual(broken.action, 'hit')
        self.assertEqual(broken.hit.string, '林桥')
        self.assertEqual(broken.hit.resolution, 'short_fallback')
        self.assertEqual(broken.hit.lookahead, 3)

    def test_single_short_stop_hits_immediately(self):
        gate = StopGate(['林桥'])
        gate.feed(1)
        hit = gate.feed(2)
        self.assertEqual(hit.action, 'hit')
        self.assertEqual(hit.hit.string, '林桥')
        self.assertEqual(hit.hit.resolution, 'exact')

    def test_half_candidate_flushed_on_eos_and_limit(self):
        for cause in ('eos', 'limit'):
            gate = StopGate(['林桥', '林桥。'])
            gate.feed(1)
            closure = gate.close(cause)
            self.assertEqual(closure.action, 'continue')
            self.assertEqual(closure.visible, [1])
            self.assertEqual(closure.events[0][0], 'stop_flush')
            self.assertEqual(closure.events[0][1]['cause'], cause)

    def test_waiting_short_closed_by_eos_resolves_short(self):
        gate = StopGate(['林桥', '林桥。'])
        gate.feed(1)
        gate.feed(2)
        closure = gate.close('eos')
        self.assertEqual(closure.action, 'hit')
        self.assertEqual(closure.hit.string, '林桥')
        self.assertEqual(closure.hit.resolution, 'closed_eos')

    def test_plain_tokens_publish_immediately(self):
        gate = StopGate(['林桥'])
        decision = gate.feed(9)  # 石，不是任何候选的起点
        self.assertEqual(decision.visible, [9])
        self.assertEqual(gate.held, [])


class StopHttpObservationTests(unittest.TestCase):
    def test_all_five_scenarios_and_replay(self):
        with running() as client:
            summaries = run_all(client, verbose=False)
        self.assertEqual(len(summaries), 5)
        for summary in summaries:
            self.assertEqual(summary['failures'], 0, summary)
        by_id = {item['id']: item for item in summaries}
        self.assertEqual((by_id['stop-long']['status'], by_id['stop-long']['reason']),
                         ('completed', 'stop'))
        self.assertEqual(by_id['stop-long']['output'], [10, 11, 7, 2, 13, 11])
        self.assertEqual(by_id['stop-fallback']['stop_match']['string'], '林桥')
        self.assertEqual(by_id['stop-fallback']['stop_match']['resolution'],
                         'short_fallback')
        self.assertEqual(by_id['stop-half-eos']['reason'], 'eos')
        self.assertEqual(by_id['stop-half-eos']['visible_text'], PIECES[1])
        self.assertEqual(by_id['stop-half-limit']['reason'], 'limit')
        self.assertEqual(by_id['stop-cancel']['status'], 'cancelled')
        self.assertEqual(by_id['stop-cancel']['visible_text'], '潮')


if __name__ == '__main__':
    unittest.main()
