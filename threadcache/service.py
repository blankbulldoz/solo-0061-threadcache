from . import archive, demo, journal
from .commands import MAX_COMMANDS
from .faults import Problem
from .fields import identifier, integer, object_fields
from .reconstruction import reconstruct


class Service:
    def __init__(self, store):
        self.store = store

    def list_runs(self):
        with self.store.transaction() as db:
            return journal.list_runs(db)

    def create(self, raw, *, demo_mode=False):
        if demo_mode:
            object_fields(raw, ('id', 'mode'), ('settings',))
            if raw['mode'] not in ('start', 'played', 'mixed'):
                raise Problem('demo_mode', '演示模式须为起点、完整轨迹或混合预填')
            preset = demo.MIXED_SETTINGS if raw['mode'] == 'mixed' else demo.SETTINGS
            settings = raw.get('settings', preset)
            played = raw['mode'] != 'start'
            commands = (demo.mixed_scenario(played=played) if raw['mode'] == 'mixed'
                        else demo.scenario(played=played))
        else:
            object_fields(raw, ('id', 'settings'))
            settings, commands = raw['settings'], []
        name = identifier(raw['id'], '运行编号')
        engine, commands = reconstruct(settings, commands)
        with self.store.transaction(write=True) as db:
            journal.create(db, name, engine.settings, commands)
        return {'id': name, 'revision': len(commands), **engine.snapshot()}

    def _load(self, db, name):
        settings, commands = journal.load(db, name)
        engine, normalized = reconstruct(settings, commands)
        return engine, normalized

    def change(self, name, raw):
        object_fields(raw, ('revision', 'command'))
        revision = integer(raw['revision'], 0, MAX_COMMANDS, '操作游标')
        with self.store.transaction(write=True) as db:
            settings, commands = journal.load(db, name)
            if revision != len(commands):
                raise Problem('stale_revision', '运行已有更新，请刷新后重新操作', 409)
            if revision == MAX_COMMANDS:
                raise Problem('journal_full', f'一次运行最多保留 {MAX_COMMANDS} 条操作', 409)
            engine, _ = reconstruct(settings, commands)
            command = engine.apply(raw['command'])
            journal.append(db, name, revision + 1, command)
        return {'id': name, 'revision': revision + 1, **engine.snapshot()}

    def inspect(self, name):
        with self.store.transaction() as db:
            engine, commands = self._load(db, name)
        return {'id': name, 'revision': len(commands), **engine.snapshot()}

    def events(self, name, after, limit):
        with self.store.transaction() as db:
            engine, _ = self._load(db, name)
        return engine.timeline.read(after, limit)

    def export(self, name):
        with self.store.transaction() as db:
            engine, commands = self._load(db, name)
        return archive.seal(engine, commands)
