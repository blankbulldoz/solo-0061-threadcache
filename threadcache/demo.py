from .catalog import MODELS
from .words import legend

SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 5, 'lanes': 2, 'token_budget': 5}
MIXED_SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 12, 'lanes': 2, 'token_budget': 5}


def submit(name, prompt, limit=4, patience=8, temperature=0, seed=0):
    return {'kind': 'submit', 'request': {'id': name, 'prompt': list(prompt), 'limit': limit,
                                          'patience': patience, 'temperature': temperature, 'seed': seed}}


def step(steps=1):
    return {'kind': 'advance', 'steps': steps}


def scenario(*, played):
    commands = [submit('river-a', [1, 2, 3, 4], temperature=0.70, seed=12),
                submit('river-b', [1, 2, 3, 4], limit=2),
                submit('short-wait', [5, 6, 7, 8], limit=4, patience=2)]
    if played:
        commands.extend([step(), step(2), {'kind': 'cancel', 'id': 'river-a'},
                         submit('stone-cold', [9, 10, 11, 12], limit=4), step(5)])
    return commands


def mixed_scenario(*, played):
    """Cold head spans steps while one request decodes, then a warm waiter runs.

    While the cold head is still prefilling at step 6, ``half-cancel`` is admitted
    with only three prompt tokens computed and is cancelled before it finishes.
    """
    commands = [submit('decode-host', [1, 2, 3, 4], limit=4, patience=30, temperature=0.70, seed=12),
                submit('cold-head', [5, 6, 7, 8, 9, 10, 11, 12, 13], limit=3, patience=30),
                submit('short-reuse', [1, 2, 3, 4, 5, 6], limit=2, patience=20),
                submit('deadline-tail', [14, 15], limit=2, patience=3),
                submit('half-cancel', [9, 10, 11, 12, 13, 14, 15], limit=2, patience=30)]
    if played:
        commands.extend([step(6), {'kind': 'cancel', 'id': 'half-cancel'}, step(4)])
    return commands


def public_catalog():
    return {'models': [model.public() for model in MODELS.values()], 'tokens': legend(),
            'demo_settings': SETTINGS.copy(), 'mixed_settings': MIXED_SETTINGS.copy()}
