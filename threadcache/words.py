from .faults import Problem
from .fields import integer

EOS = 0
PIECES = ('', '林', '桥', '钟', '灯', '云', '岸', '潮', '舟', '石', '雨', '纸', '弦', '声', '。', '｜')


def prompt_ids(raw, maximum):
    if not isinstance(raw, list) or not 1 <= len(raw) <= maximum:
        raise Problem('prompt_length', f'提示须含 1 至 {maximum} 个词元')
    return tuple(integer(item, 1, len(PIECES) - 1, '提示词元编号') for item in raw)


def text(tokens):
    return ''.join(PIECES[token] for token in tokens)


def legend():
    return [{'id': token, 'piece': piece, 'eos': token == EOS} for token, piece in enumerate(PIECES)]
