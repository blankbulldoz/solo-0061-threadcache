from pathlib import Path


ROOT = Path(__file__).resolve().parent / 'web'
ASSETS = {
    '/': ('index.html', 'text/html'),
    '/styles.css': ('styles.css', 'text/css'),
    '/layout.css': ('layout.css', 'text/css'),
    '/main.js': ('main.js', 'text/javascript'),
    '/http.js': ('http.js', 'text/javascript'),
    '/render.js': ('render.js', 'text/javascript'),
    '/subscribe': ('subscribe.html', 'text/html'),
    '/subscribe.js': ('subscribe.js', 'text/javascript'),
}


def read(path):
    if path not in ASSETS:
        return None
    name, mime = ASSETS[path]
    return (ROOT / name).read_bytes(), f'{mime}; charset=utf-8'
