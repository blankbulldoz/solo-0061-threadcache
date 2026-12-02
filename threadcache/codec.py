import hashlib
import json

from .faults import Problem


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _canonical_numbers(value):
    if isinstance(value, dict):
        return {key: _canonical_numbers(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_numbers(child) for child in value]
    if type(value) is float and value.is_integer():
        return int(value)
    return value


def digest(value):
    # JSON clients may send the same whole number as 0, 0.0 or 0e0.
    return hashlib.sha256(encode(_canonical_numbers(value)).encode('utf-8')).hexdigest()


def _decode_pairs(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate key')
        result[name] = value
    return result


def _nonfinite(_):
    raise ValueError('non-finite number')


def decode(raw):
    try:
        text = raw.decode('utf-8') if isinstance(raw, bytes) else raw
        # Exclude lone surrogate escapes before identifiers or messages are echoed.
        value = json.loads(text, object_pairs_hook=_decode_pairs, parse_constant=_nonfinite)
        encode(value).encode('utf-8')
        return value
    except (ValueError, RecursionError) as exc:
        raise Problem('json', '需要有效的 UTF-8 JSON，字段名须唯一且数字须有限', 400) from exc
