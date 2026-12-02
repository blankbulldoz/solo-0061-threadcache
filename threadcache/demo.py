from .catalog import MODELS
from .words import legend

SETTINGS = {'model': 'spruce', 'page_size': 2, 'pages': 5, 'lanes': 2, 'token_budget': 5}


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


def public_catalog():
    return {'models': [model.public() for model in MODELS.values()], 'tokens': legend(),
            'demo_settings': SETTINGS.copy()}
