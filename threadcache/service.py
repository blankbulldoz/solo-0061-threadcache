from . import archive, demo, journal
from .commands import MAX_COMMANDS
from .faults import Problem
from .fields import identifier, integer, object_fields
from .reconstruction import reconstruct
from .stream import DEFAULT_STREAM_CAPACITY, EventHub


class Service:
    def __init__(self, store, stream_capacity=DEFAULT_STREAM_CAPACITY):
        self.store = store
        self.hub = EventHub(stream_capacity)

    def list_runs(self):
        with self.store.transaction() as db:
            return journal.list_runs(db)

    def create(self, raw, *, demo_mode=False):
        if demo_mode:
            object_fields(raw, ('id', 'mode'))
            if raw['mode'] not in ('start', 'played'):
                raise Problem('demo_mode', '演示模式须为起点或完整轨迹')
            settings = demo.SETTINGS
            commands = demo.scenario(played=raw['mode'] == 'played')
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
            before = len(engine.timeline.rows)
            command = engine.apply(raw['command'])
            journal.append(db, name, revision + 1, command)
            new_events = engine.timeline.rows[before:]
        # 提交之后再扇出：订阅重连时从 SQLite 重建一定能看到这批事件。
        self.hub.publish(name, new_events)
        return {'id': name, 'revision': revision + 1, **engine.snapshot()}

    def inspect(self, name):
        with self.store.transaction() as db:
            engine, commands = self._load(db, name)
        return {'id': name, 'revision': len(commands), **engine.snapshot()}

    def events(self, name, after, limit):
        with self.store.transaction() as db:
            engine, _ = self._load(db, name)
        return engine.timeline.read(after, limit)

    def timeline(self, name):
        """一次一致重建得到的完整有序事件行，供订阅回放使用。"""
        with self.store.transaction() as db:
            engine, _ = self._load(db, name)
            return list(engine.timeline.rows)

    def subscriptions(self, name):
        with self.store.transaction() as db:
            journal.load(db, name)
        stats = self.hub.stats(name)
        return {'run': name, 'capacity': self.hub.capacity,
                'subscriptions': stats['subscriptions'],
                'recent': stats['recent']}

    def export(self, name):
        with self.store.transaction() as db:
            engine, commands = self._load(db, name)
        return archive.seal(engine, commands)
