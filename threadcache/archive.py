from .codec import digest
from .faults import Problem
from .fields import object_fields
from .reconstruction import reconstruct

FORMAT = 'threadcache/1'


def seal(engine, commands):
    payload = {'format': FORMAT, 'settings': engine.settings.public(),
               'signature': engine.model.signature, 'commands': commands,
               'evidence': {'snapshot': digest(engine.snapshot()), 'timeline': digest(engine.timeline.rows)}}
    return {**payload, 'checksum': digest(payload)}


def verify(raw):
    object_fields(raw, ('format', 'settings', 'signature', 'commands', 'evidence', 'checksum'))
    if raw['format'] != FORMAT:
        raise Problem('archive_format', '轨迹档案版本无法读取')
    payload = {key: value for key, value in raw.items() if key != 'checksum'}
    if digest(payload) != raw['checksum']:
        raise Problem('archive_checksum', '轨迹档案校验值不匹配')
    engine, commands = reconstruct(raw['settings'], raw['commands'])
    if engine.model.signature != raw['signature']:
        raise Problem('archive_model', '当前权重身份与原运行不同')
    if raw != seal(engine, commands):
        raise Problem('archive_evidence', '现有模型重算结果与档案证据不一致')
    return {'verified': True, 'revision': len(commands), 'snapshot': engine.snapshot(),
            'checksum': raw['checksum']}
