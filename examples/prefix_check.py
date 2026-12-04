#!/usr/bin/env python3
"""弦栈前缀缓存验证 · 一次运行入口。

用法（在仓库根目录）：

    python3 -m examples.prefix_check            # 运行全部用例 + 故障自检 + 写证据档案
    python3 -m examples.prefix_check all        # 同上
    python3 -m examples.prefix_check reference   # 只打印可独立复查的黄金数值参照表
    python3 -m examples.prefix_check drill       # 只运行三类故障注入自检
    python3 -m examples.prefix_check case ancestor-chain
    python3 -m examples.prefix_check case share-cancel

退出码 0 表示全部检查通过；任一检查失败退出码为 1，报告中给出具体前缀、
物理页号与最先偏离的生成位置。证据 JSON 默认写到 evidence/prefix_cache_evidence.json，
可用 --evidence PATH 改路径，--no-evidence 不写文件。

也可直接运行本文件：python3 examples/prefix_check.py。
"""

import argparse
import json
import sys
from pathlib import Path

# 允许 `python3 examples/prefix_check.py` 直接执行时找到仓库内的 threadcache 包。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from threadcache.prefix_audit import (  # noqa: E402
    DEFAULT_EVIDENCE,
    golden_table,
    render_bundle,
    render_case,
    render_reference_table,
    run_audit,
    run_case_by_id,
)

CASE_CHOICES = [
    'golden', 'ancestor-guard', 'ancestor-chain', 'share-cancel',
    'reuse-w2', 'reuse-w4', 'signature-guard',
    'drill-qualification', 'drill-causal', 'drill-ownership',
]


def _print_json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='python3 -m examples.prefix_check',
        description='弦栈前缀缓存可重复验证：资格、因果数值、共享撤销三层证据。')
    parser.add_argument('command', nargs='?', default='all',
                        choices=['all', 'reference', 'drill', 'case'],
                        help='all=全部检查（默认）；reference=黄金数值表；'
                             'drill=故障注入自检；case=单个用例')
    parser.add_argument('--case', dest='case_id', choices=CASE_CHOICES,
                        help='command=case 时指定用例编号')
    parser.add_argument('--evidence', default=str(DEFAULT_EVIDENCE),
                        help=f'证据 JSON 输出路径（默认 {DEFAULT_EVIDENCE}）')
    parser.add_argument('--no-evidence', action='store_true',
                        help='不写证据 JSON 文件')
    parser.add_argument('--json', action='store_true',
                        help='以 JSON 输出完整证据包（all 模式）')
    args = parser.parse_args(argv)

    if args.command == 'reference':
        print(render_reference_table(golden_table()))
        return 0

    if args.command == 'case':
        if not args.case_id:
            parser.error('command=case 时必须用 --case 指定用例：'
                         + ', '.join(CASE_CHOICES))
        try:
            result = run_case_by_id(args.case_id)
        except KeyError as exc:
            print(f'未知用例：{exc}', file=sys.stderr)
            return 2
        print(render_case(result))
        return 0 if result.ok else 1

    if args.command == 'drill':
        bundle = run_audit(write=False, include_cases=False, include_drills=True,
                           include_golden=False)
        print(render_bundle(bundle))
        return 0 if all(d.ok for d in bundle.drills) else 1

    # all
    write = not args.no_evidence
    evidence_path = args.evidence if write else None
    bundle = run_audit(write=write, evidence_path=evidence_path)
    if args.json:
        _print_json(bundle.to_dict())
    else:
        print(render_bundle(bundle, evidence_path=bundle.evidence_path))
    if write and not args.json:
        print(f'\n证据档案已写入：{bundle.evidence_path}')
    return 0 if bundle.ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
