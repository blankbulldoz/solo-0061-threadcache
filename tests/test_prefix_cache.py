"""弦栈前缀缓存验证的 unittest 包装。

直接运行：

    python3 -m unittest tests.test_prefix_cache -v
    或
    python3 tests/test_prefix_cache.py

富文本中文报告与证据 JSON 由 ``python3 -m examples.prefix_check all`` 提供；
本文件把同一套三层证据（资格 / 因果数值 / 采样与所有权 / 故障自检）接入
标准 unittest，便于 ``python3 -m unittest discover -s tests`` 收集。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from threadcache.prefix_audit import run_audit  # noqa: E402


class PrefixCacheVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 证据写到临时文件，避免单元测试污染仓库 evidence/；CLI 运行才落正式档案。
        cls.tmp = tempfile.TemporaryDirectory(prefix='prefix-audit-')
        cls.evidence_path = Path(cls.tmp.name) / 'prefix_cache_evidence.json'
        cls.bundle = run_audit(write=True, evidence_path=cls.evidence_path)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_overall_audit_passes(self):
        self.assertTrue(
            self.bundle.ok,
            msg='\n'.join(
                f'{c.id}: ' + '; '.join(
                    f'[{ch.layer}] {ch.name}: {ch.message}'
                    for ch in c.checks if not ch.ok)
                for c in self.bundle.cases + self.bundle.drills if not c.ok))

    def test_evidence_artifact_is_valid_json(self):
        data = json.loads(self.evidence_path.read_text(encoding='utf-8'))
        self.assertEqual(data['schema'], 'prefix-cache-evidence/1')
        self.assertTrue(data['summary']['overall_ok'])
        self.assertGreaterEqual(data['summary']['cases_total'], 7)
        self.assertEqual(data['summary']['drills_failed'], 0)

    def test_three_required_situations_present(self):
        ids = {c.id for c in self.bundle.cases}
        self.assertIn('ancestor-guard', ids)    # 同页内词元、祖先不同
        self.assertIn('ancestor-chain', ids)    # 链式碰撞 + 物理页身份
        self.assertIn('share-cancel', ids)      # 真共享后撤销一方
        self.assertIn('reuse-w2', ids)          # 真正复用（页宽 2）
        self.assertIn('reuse-w4', ids)          # 真正复用（页宽 4）

    def test_fault_drills_actually_detect_defects(self):
        drills = {d.id: d for d in self.bundle.drills}
        for drill_id in ('drill-qualification', 'drill-causal', 'drill-ownership'):
            with self.subTest(drill=drill_id):
                self.assertIn(drill_id, drills)
                self.assertTrue(drills[drill_id].ok,
                                msg=f'{drill_id} 自检未检出注入故障：'
                                    + '; '.join(ch.message for ch in drills[drill_id].checks
                                                if not ch.ok))


if __name__ == '__main__':
    unittest.main(verbosity=2)
