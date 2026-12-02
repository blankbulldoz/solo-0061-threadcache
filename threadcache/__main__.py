import argparse
from pathlib import Path

from .httpd import Server


def main():
    parser = argparse.ArgumentParser(description='启动弦栈推理工作台')
    parser.add_argument('--host', default='127.0.0.1', help='服务监听地址')
    parser.add_argument('--port', type=int, default=8761, help='HTTP 服务端口')
    parser.add_argument('--database', type=Path, default=Path('.threadcache-data/runs.sqlite3'), help='运行记录库路径')
    args = parser.parse_args()
    with Server((args.host, args.port), args.database) as server:
        address, port = server.server_address
        print(f'弦栈已启动：http://{address}:{port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
