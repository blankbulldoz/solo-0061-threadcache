"""结构约束生成。

请求可以携带一个 ``constraint``，声明若干“由现有词元组成的结构”。结构用与词表
一致的字符书写，例如 ``林｜桥。`` 或 ``林｜桥。｜钟。``；其中 ``{字段名}`` 是
字段槽，字段的候选值是一组不同长度的词元串，例如
``{"head": ["林", "钟林"]}``。

编译后，每个请求在每次解码时得到两层允许集合：

- ``local_allowed``：结构自动机在当前输出前缀下的局部合法后继（含结束符 0，
  仅当当前前缀本身已是一个完整结构）；
- ``allowed``：再经过输出配额前瞻后的有效后继——选择某个字符后，若沿最短剩余
  结构仍无法在 ``limit`` 个可见词元内收尾，该字符会被配额剪枝并记入
  ``quota_blocked``。

采样仍走 :func:`threadcache.sampler.choose` 的同一温度、同一种子与同一抽彩
位置，只是把分布限制在 ``allowed`` 上。无约束请求不经过本模块，行为与基线完全
一致。
"""

import re
from itertools import product

from .faults import Problem
from .fields import object_fields
from .words import EOS, PIECES

# 可见词元字符 -> 词元编号（词表 0 是结束符，其余均为可见字符）。
PIECE_ID = {piece: token for token, piece in enumerate(PIECES) if piece}

SLOT_NAME = re.compile(r'[a-z][a-z0-9_]{0,15}\Z')

MAX_STRUCTURES = 8
MAX_PATTERN_CHARS = 64
MAX_FIELDS_PER_PATTERN = 6
MAX_VALUES_PER_FIELD = 8
MAX_VALUE_CHARS = 8
MAX_CONCRETE_SEQUENCES = 256


def _piece_ids(text, label):
    """把由现有词元字符组成的字符串转成词元编号元组。"""
    ids = []
    for char in text:
        token = PIECE_ID.get(char)
        if token is None:
            raise Problem('constraint_token',
                           f'{label}中的字符 {char!r} 不在现有词表内，结构只能由词表词元组成')
        ids.append(token)
    return tuple(ids)


def parse_pattern(pattern):
    """把模式串解析为项目序列：``('lit', token)`` 或 ``('field', name)``。"""
    if not isinstance(pattern, str) or not 1 <= len(pattern) <= MAX_PATTERN_CHARS:
        raise Problem('constraint_pattern',
                      f'结构模式须为 1 至 {MAX_PATTERN_CHARS} 个词元字符或字段占位符')
    items = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == '{':
            end = pattern.find('}', i + 1)
            if end == -1:
                raise Problem('constraint_pattern', f'结构 {pattern!r} 的字段占位符缺少右花括号')
            name = pattern[i + 1:end]
            if not SLOT_NAME.fullmatch(name):
                raise Problem('constraint_pattern',
                              f'字段名 {name!r} 须为 1 至 16 位小写字母、数字或下划线且以字母开头')
            items.append(('field', name))
            i = end + 1
        elif char == '}':
            raise Problem('constraint_pattern', f'结构 {pattern!r} 出现多余的右花括号')
        else:
            items.append(('lit', _piece_ids(char, '结构模式')[0]))
            i += 1
    if not items:
        raise Problem('constraint_pattern', '结构模式不能为空')
    return tuple(items)


def parse_fields(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise Problem('constraint_fields', '字段候选值须为对象：字段名 -> 候选值字符串列表')
    if len(raw) > MAX_FIELDS_PER_PATTERN:
        raise Problem('constraint_fields', f'每个结构至多声明 {MAX_FIELDS_PER_PATTERN} 个字段')
    parsed = {}
    for name, values in raw.items():
        if not isinstance(name, str) or not SLOT_NAME.fullmatch(name):
            raise Problem('constraint_fields', f'字段名 {name!r} 不合法')
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_VALUES_PER_FIELD:
            raise Problem('constraint_fields',
                          f'字段 {name} 须提供 1 至 {MAX_VALUES_PER_FIELD} 个候选值')
        choices = []
        seen = set()
        for value in values:
            if not isinstance(value, str) or not 1 <= len(value) <= MAX_VALUE_CHARS:
                raise Problem('constraint_fields',
                              f'字段 {name} 的候选值须为 1 至 {MAX_VALUE_CHARS} 个现有词元字符')
            ids = _piece_ids(value, f'字段 {name} 的候选值')
            if ids in seen:
                raise Problem('constraint_fields', f'字段 {name} 的候选值 {value!r} 重复')
            seen.add(ids)
            choices.append(ids)
        parsed[name] = tuple(choices)
    return parsed


def _parse_structure(spec):
    """返回 (规范化 wire 片段, 模式项目, 已解析字段)。"""
    if isinstance(spec, str):
        pattern_text, fields_raw = spec, None
    elif isinstance(spec, dict):
        object_fields(spec, ('pattern',), ('fields',))
        pattern_text, fields_raw = spec['pattern'], spec.get('fields')
    else:
        raise Problem('constraint_structure', '每个结构须为模式字符串或 {"pattern": ..., "fields": ...} 对象')
    items = parse_pattern(pattern_text)
    fields = parse_fields(fields_raw)
    used = {name for kind, name in items if kind == 'field'}
    declared = set(fields)
    if used != declared:
        missing = sorted(used - declared)
        extra = sorted(declared - used)
        if missing:
            raise Problem('constraint_fields', f'模式 {pattern_text!r} 的字段 {missing} 没有候选值')
        raise Problem('constraint_fields', f'字段 {extra} 未在模式 {pattern_text!r} 中出现')
    wire_fields = {name: [''.join(PIECES[token] for token in value) for value in choices]
                   for name, choices in fields.items()}
    wire = {'pattern': pattern_text, 'fields': wire_fields}
    return wire, items, fields


class Constraint:
    """编译后的结构约束；所有方法均为纯函数式查询，可随操作确定性重建。"""

    def __init__(self, wire, sequences, terminals):
        self.wire = wire
        # 去重后的全部具体结构词元序列（插入顺序稳定）。
        self.sequences = tuple(sequences)
        # 完整序列 -> 命中的字段标注列表（同一词元串可能对应多种切分）。
        self.terminals = terminals

    def public(self):
        """返回可持久化、可再次解析的规范化 JSON 数据。"""
        return self.wire

    def shortest_length(self):
        return min(len(sequence) for sequence in self.sequences)

    def matches(self, output):
        """把已生成可见词元读回为下游标记（字段取值）。"""
        return [dict(match) for match in self.terminals.get(tuple(output), ())]

    def options(self, output, limit):
        """计算当前输出下的局部合法集合与配额前瞻后的有效集合。

        返回字典：
        - ``terminal``：当前输出是否恰好是一个完整结构（结束符可被抽样）；
        - ``local_allowed``：结构自动机的全部局部后继可见词元（升序）；
        - ``allowed``：实际送入采样器的词元，含可能的结束符 0（升序）；
        - ``quota_blocked``：局部合法但无法在剩余配额内收尾的字符及证据；
        - ``remaining``：当前剩余可见词元配额。
        """
        out = tuple(output)
        n = len(out)
        local_suffix = {}
        terminal = out in self.terminals
        for sequence in self.sequences:
            if len(sequence) < n or sequence[:n] != out:
                continue
            if len(sequence) == n:
                terminal = True
                continue
            token = sequence[n]
            suffix_after = len(sequence) - n - 1
            best = local_suffix.get(token)
            if best is None or suffix_after < best:
                local_suffix[token] = suffix_after

        remaining = limit - n
        allowed_visible = []
        quota_blocked = []
        for token in sorted(local_suffix):
            min_total = n + 1 + local_suffix[token]
            if min_total <= limit:
                allowed_visible.append(token)
            else:
                quota_blocked.append({
                    'token': token,
                    'piece': PIECES[token],
                    'min_total': min_total,
                    'limit': limit,
                    'remaining': remaining,
                })
        allowed = list(allowed_visible)
        if terminal:
            allowed.append(EOS)
        allowed.sort()
        return {
            'terminal': terminal,
            'local_allowed': sorted(local_suffix),
            'allowed': tuple(allowed),
            'quota_blocked': quota_blocked,
            'remaining': remaining,
            'structure_count': len(self.wire['structures']),
        }


def parse_constraint(raw):
    """校验并编译请求中的结构约束；``None`` 表示无约束。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {'structures': [raw]}
    if isinstance(raw, list):
        raw = {'structures': raw}
    if not isinstance(raw, dict):
        raise Problem('constraint', 'constraint 须为 {"structures": [...]} 对象或模式字符串')
    object_fields(raw, ('structures',))
    specs = raw['structures']
    if not isinstance(specs, list) or not 1 <= len(specs) <= MAX_STRUCTURES:
        raise Problem('constraint_structures',
                      f'须指定 1 至 {MAX_STRUCTURES} 种结构')

    wire_structures = []
    terminals = {}
    expansion_total = 0
    for structure_index, spec in enumerate(specs):
        wire, items, fields = _parse_structure(spec)
        wire_structures.append(wire)
        slot_names = [name for kind, name in items if kind == 'field']
        choice_lists = [fields[name] for name in slot_names]
        pattern_expansions = 1
        for choices in choice_lists:
            pattern_expansions *= len(choices)
        expansion_total += pattern_expansions
        if pattern_expansions > MAX_CONCRETE_SEQUENCES or expansion_total > MAX_CONCRETE_SEQUENCES:
            raise Problem('constraint_size',
                          f'结构展开后的具体序列超过 {MAX_CONCRETE_SEQUENCES} 条上限，请收窄字段候选')
        for combo in product(*choice_lists) if choice_lists else ((),):
            sequence = []
            markers = {}
            choice_index = 0
            for kind, item in items:
                if kind == 'lit':
                    sequence.append(item)
                else:
                    field_name = item
                    chosen = combo[choice_index]
                    choice_index += 1
                    sequence.extend(chosen)
                    markers[field_name] = ''.join(PIECES[token] for token in chosen)
            key = tuple(sequence)
            terminals.setdefault(key, []).append({
                'structure': structure_index,
                'pattern': wire['pattern'],
                'fields': markers,
            })

    wire = {'structures': wire_structures}
    return Constraint(wire, list(terminals.keys()), terminals)
