import math
import re

from .faults import Problem

IDENTIFIER = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}', re.ASCII)


def object_fields(value, required, optional=()):
    if not isinstance(value, dict):
        raise Problem('object', '请提供 JSON 对象')
    missing = sorted(set(required) - value.keys())
    extra = sorted(value.keys() - set(required) - set(optional))
    if missing or extra:
        description = '、'.join(missing or extra)
        kind = '缺少字段' if missing else '未知字段'
        raise Problem('fields', f'{kind}：{description}')
    return value


def identifier(value, label):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise Problem('identifier', f'{label}应为 1 至 32 位小写字母、数字、下划线或连字符')
    return value


def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise Problem('integer', f'{label}必须是 {low} 至 {high} 的整数')
    return value


def decimal(value, low, high, label):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise Problem('number', f'{label}必须是 {low} 至 {high} 的有限数值')
    return float(value)
