from .commands import MAX_COMMANDS
from .engine import Engine
from .faults import Problem
from .settings import parse_settings


def reconstruct(settings, commands):
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
        raise Problem('commands_length', f'档案须包含至多 {MAX_COMMANDS} 条运行操作')
    engine = Engine(parse_settings(settings))
    normalized = [engine.apply(command) for command in commands]
    return engine, normalized
