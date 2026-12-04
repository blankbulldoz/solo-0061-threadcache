"""自定义终止串的流式匹配闸门。

词表是字符级的（见 :mod:`threadcache.words`），因此终止串按字符一一映射为
词元序列。多个终止串可能在同一起点构成前缀关系，例如 ``林桥`` 与 ``林桥。``：

- 已生成但仍可能接出更长候选的词元先扣在闸门里，不进入对外可见的
  ``Sequence.output``；已经公开的词元只追加、从不撤回。
- 当较短的终止串已完整命中、而同一起点的更长终止串仍可延伸时，闸门进入
  ``waiting``，多放一个解码词元来消歧：
  * 新词元接出长串 -> 按最长串收尾（``long``）；
  * 新词元接不上 -> 按此前已完整匹配的短串收尾（``short_fallback``），
    这个消歧词元只留在解码轨迹里，不进入可见输出；
  * EOS / 配额在等待中到达 -> 同样按已匹配的短串收尾（``closed_*``）。
- 若扣下的只是任何候选都未完整命中的半截前缀，而 EOS 或配额终止请求，
  半截文本作为普通文本放行到可见输出（``stop_flush``）。
- 人工撤销不走关闭流程：闸门中冻结的候选不补发表，撤销事件与快照中的
  已公开输出保持一致。
"""

from dataclasses import dataclass, field

from .faults import Problem
from .words import PIECES

PIECE_ID = {piece: token for token, piece in enumerate(PIECES) if piece}

MAX_STOP_STRINGS = 8
MAX_STOP_LENGTH = 16


def _token_pattern_from_ids(item):
    if not isinstance(item, list) or not item:
        return None
    if not all(isinstance(token, int) and not isinstance(token, bool)
               and 1 <= token < len(PIECES) for token in item):
        return None
    return ''.join(PIECES[token] for token in item)


def parse_stop_strings(raw):
    """校验请求中的 ``stop`` / ``stop_strings``，返回去重后的字符串元组。

    接受中文终止串（按字符映射词表）、字符串数组，以及词元编号数组
    （``[1, 2]`` 或 ``[[1, 2], [1, 2, 14]]``）；规范化后统一为词表字符串。
    """
    if raw is None:
        return ()
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, list):
        if not raw:
            values = []
        elif all(isinstance(item, str) for item in raw):
            values = raw
        elif all(isinstance(item, int) and not isinstance(item, bool) for item in raw):
            # 单个词元序列，如 stop: [1, 2] -> 「林桥」。
            canonical = _token_pattern_from_ids(raw)
            if canonical is None:
                raise Problem('stop_string', '词元编号须在 1 至 15 之间且序列非空')
            values = [canonical]
        elif all(isinstance(item, list) for item in raw):
            # 多个词元序列，如 stop: [[1, 2], [1, 2, 14]]。
            values = []
            for item in raw:
                canonical = _token_pattern_from_ids(item)
                if canonical is None:
                    raise Problem('stop_string', '每个终止词元序列须为非空的 1 至 15 编号数组')
                values.append(canonical)
        else:
            raise Problem('stop_string', '终止串须为词表文本、词元编号或其数组')
    else:
        raise Problem('stop_string', '终止串须为非空字符串或字符串数组')
    if not values:
        # 规范化后的请求总会带上 stop: []；空列表等价于不配置终止串。
        return ()
    if len(values) > MAX_STOP_STRINGS:
        raise Problem('stop_string', f'一次请求最多配置 {MAX_STOP_STRINGS} 个终止串')
    result = []
    for value in values:
        if not value:
            raise Problem('stop_string', '终止串不能是空字符串')
        if len(value) > MAX_STOP_LENGTH:
            raise Problem('stop_string', f'单个终止串至多 {MAX_STOP_LENGTH} 个字符')
        for char in value:
            if char not in PIECE_ID:
                allowed = ''.join(PIECES[token] for token in range(1, len(PIECES)))
                raise Problem('stop_string',
                              f'终止串「{value}」含词表外字符「{char}」；当前词表可见字符为：{allowed}')
        if value not in result:
            result.append(value)
    return tuple(result)


def token_patterns(strings):
    return tuple(tuple(PIECE_ID[char] for char in value) for value in strings)


@dataclass(frozen=True)
class StopHit:
    """一次终止串命中的完整证据。"""
    string: str
    tokens: tuple
    resolution: str
    lookahead: int | None = None

    def public(self):
        return {'string': self.string, 'tokens': list(self.tokens),
                'resolution': self.resolution,
                'lookahead': None if self.lookahead is None else self.lookahead,
                'text': ''.join(PIECES[token] for token in self.tokens)}


@dataclass
class Decision:
    """闸门对一个词元或一次关闭信号的处理决定。"""
    action: str = 'continue'          # 'continue' | 'hit'
    visible: list = field(default_factory=list)   # 现在可追加到可见输出的词元
    events: list = field(default_factory=list)    # [(kind, payload), ...]
    hit: StopHit | None = None


class StopGate:
    """维护同一起点最长匹配所需的候选窗口与等待状态。

    状态只来自请求配置和已处理的解码词元，运行重建时按同一操作序列重放
    即可逐位还原，因此不需要持久化。
    """

    def __init__(self, strings):
        self.strings = tuple(strings)
        self.patterns = token_patterns(self.strings)
        self.held = []
        self.waiting = False

    def snapshot(self):
        return {'strings': list(self.strings), 'held': list(self.held),
                'held_text': ''.join(PIECES[token] for token in self.held),
                'waiting': self.waiting}

    def _exact(self, window):
        for index, pattern in enumerate(self.patterns):
            if pattern == tuple(window):
                return index
        return None

    def _alive(self, extended):
        target = tuple(extended)
        return [index for index, pattern in enumerate(self.patterns)
                if len(pattern) >= len(target) and pattern[:len(target)] == target]

    def _match_event(self, hit, *, extra=None):
        payload = {'stop': hit.string, 'stop_tokens': list(hit.tokens),
                   'resolution': hit.resolution}
        if hit.lookahead is not None:
            payload['lookahead'] = hit.lookahead
            payload['lookahead_piece'] = PIECES[hit.lookahead]
        if extra:
            payload.update(extra)
        return ('stop_match', payload)

    def _resolve_exact(self, index, resolution, *, lookahead=None, event_extra=None):
        hit = StopHit(self.strings[index], self.patterns[index], resolution, lookahead)
        event = self._match_event(hit, extra=event_extra)
        self.held = []
        self.waiting = False
        return Decision(action='hit', events=[event], hit=hit)

    def _extend(self, extended):
        """窗口已扩展为 ``extended`` 且至少一个候选仍前缀匹配。"""
        self.held = list(extended)
        exact_index = self._exact(extended)
        alive = self._alive(extended)
        if exact_index is not None:
            longer = [index for index in alive if len(self.patterns[index]) > len(extended)]
            if longer:
                # 短串已完整命中，但同一起点的长串还能接：按契约等一个词元。
                self.waiting = True
                payload = {
                    'matched': self.strings[exact_index],
                    'matched_tokens': list(self.patterns[exact_index]),
                    'held': list(extended),
                    'held_text': ''.join(PIECES[token] for token in extended),
                    'longer': [self.strings[index] for index in longer],
                    'longer_tokens': [list(self.patterns[index]) for index in longer],
                }
                return Decision(events=[('stop_wait', payload)])
            resolution = 'long' if self.waiting else 'exact'
            return self._resolve_exact(exact_index, resolution)
        self.waiting = False
        payload = {
            'held': list(extended),
            'held_text': ''.join(PIECES[token] for token in extended),
            'alive': [self.strings[index] for index in alive],
            'alive_tokens': [list(self.patterns[index]) for index in alive],
        }
        return Decision(events=[('stop_candidate', payload)])

    def feed(self, token):
        """处理一个非 EOS 解码词元，返回 :class:`Decision`。"""
        observations = []
        visible = []
        if self.held:
            extended = self.held + [token]
            if self._alive(extended):
                decision = self._extend(extended)
                decision.visible = visible
                return decision
            # 延伸失败：先看被扣窗口本身是否已是完整短串。
            exact_index = self._exact(self.held)
            if exact_index is not None:
                # 等待长串消歧时，这个词元证明长串接不上 -> 退回已匹配短串。
                resolution = 'short_fallback' if self.waiting else 'exact'
                decision = self._resolve_exact(exact_index, resolution, lookahead=token)
                return decision
            # 只是半截前缀且后续接不上：旧窗口作为普通文本放行，再把当前
            # 词元当作新窗口的第一个词元重新判定。
            flushed = list(self.held)
            visible.extend(flushed)
            observations.append(('stop_flush', {
                'tokens': flushed, 'text': ''.join(PIECES[item] for item in flushed),
                'cause': 'candidate_break'}))
            self.held = []
            self.waiting = False
        # 没有活动窗口（或刚放行旧窗口）：判断当前词元是否开启新候选。
        starts = [index for index, pattern in enumerate(self.patterns) if pattern[0] == token]
        if not starts:
            visible.append(token)
            return Decision(action='continue', visible=visible, events=observations)
        decision = self._extend([token])
        decision.visible = visible
        decision.events = observations + decision.events
        return decision

    def close(self, cause):
        """EOS 或输出配额终止时关闭闸门。

        ``cause`` 为 ``'eos'`` 或 ``'limit'``。人工撤销不调用本方法。
        """
        if not self.held:
            return Decision()
        exact_index = self._exact(self.held)
        if exact_index is not None:
            return self._resolve_exact(exact_index, f'closed_{cause}')
        flushed = list(self.held)
        self.held = []
        self.waiting = False
        return Decision(
            visible=flushed,
            events=[('stop_flush', {
                'tokens': flushed, 'text': ''.join(PIECES[item] for item in flushed),
                'cause': cause})])
