from .catalog import get_model
from .codec import decode, encode
from .commands import MAX_COMMANDS
from .faults import Problem


def create(db, name, settings, commands):
    if db.execute('SELECT 1 FROM runs WHERE id = ?', (name,)).fetchone():
        raise Problem('run_exists', '已有同编号推理运行', 409)
    if db.execute('SELECT count(*) FROM runs').fetchone()[0] >= 64:
        raise Problem('runs_full', '当前数据库可保留至多 64 次运行', 409)
    model = get_model(settings.model)
    db.execute('INSERT INTO runs VALUES (?, ?, ?)', (name, encode(settings.public()), model.signature))
    db.executemany('INSERT INTO commands VALUES (?, ?, ?)',
                   ((name, revision, encode(command)) for revision, command in enumerate(commands, 1)))


def load(db, name):
    row = db.execute('SELECT settings, signature FROM runs WHERE id = ?', (name,)).fetchone()
    if row is None:
        raise Problem('run_missing', '找不到该推理运行', 404)
    settings, signature = decode(row[0]), row[1]
    if get_model(settings['model']).signature != signature:
        raise Problem('model_changed', '运行所绑定的权重已改变，无法重建轨迹', 409)
    commands = [decode(body) for (body,) in db.execute(
        'SELECT body FROM commands WHERE run_id = ? ORDER BY revision', (name,))]
    return settings, commands


def append(db, name, revision, command):
    if revision > MAX_COMMANDS:
        raise Problem('journal_full', f'一次运行最多保留 {MAX_COMMANDS} 条操作', 409)
    db.execute('INSERT INTO commands VALUES (?, ?, ?)', (name, revision, encode(command)))


def list_runs(db):
    return [{'id': name, 'model': decode(settings)['model'], 'revision': revision}
            for name, settings, revision in db.execute('''
                SELECT r.id, r.settings, count(c.revision) FROM runs AS r
                LEFT JOIN commands AS c on c.run_id = r.id
                GROUP BY r.id ORDER BY r.id
            ''')]
