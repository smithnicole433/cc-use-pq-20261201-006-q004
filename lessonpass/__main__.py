from __future__ import annotations

import argparse
import getpass
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import archive, directory, protocol
from .crypto import Secrets
from .http_api import Server
from .operations import Service
from .storage import Store


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="共用阅读终端身份服务")
    command.add_argument("--db", required=True, type=Path, help="本地 SQLite 数据库")
    command.add_argument("--key", required=True, type=Path, help="与数据库一同保管的服务密钥")
    modes = command.add_subparsers(dest="command", required=True)
    setup = modes.add_parser("init", help="初始化数据库和首位管理员")
    setup.add_argument("--owner", required=True, help="管理员用户名")
    setup.add_argument("--name", required=True, help="管理员显示名")
    setup.add_argument("--password-stdin", action="store_true", help="从标准输入读取一行口令")
    serve = modes.add_parser("serve", help="在 127.0.0.1 监听本地 API")
    serve.add_argument("--port", type=int, default=8080)
    backup = modes.add_parser("backup", help="生成一个新的一致性备份")
    backup.add_argument("--output", required=True, type=Path)
    modes.add_parser("inspect", help="检查备份、记录数量和密钥是否匹配")
    recover = modes.add_parser("restore", help="从经过校验的备份恢复到新库")
    recover.add_argument("--output", required=True, type=Path)
    recover.add_argument("--password-stdin", action="store_true")
    return command


def read_password(args: argparse.Namespace) -> str:
    if args.password_stdin:
        password = protocol.password(sys.stdin.readline(260).removesuffix("\n"))
    else:
        password = protocol.password(getpass.getpass("管理员口令："))
        confirmation = getpass.getpass("再输一次：")
        if confirmation != password:
            raise protocol.invalid("两次口令不一致")
    return password


def init(args: argparse.Namespace) -> None:
    username = protocol.USERNAME(args.owner)
    name = protocol.NAME(args.name)
    password = read_password(args)
    if not args.key.exists():
        if args.db.exists():
            raise RuntimeError("数据库已存在，请恢复其密钥后再操作")
        try:
            Secrets.create(args.key)
        except FileExistsError:
            pass
    store = Store(args.db, Secrets.read(args.key))
    store.initialize()
    with store.transaction() as tx:
        result = directory.bootstrap(tx, username, name, password)
    print(json.dumps(result, ensure_ascii=False))


def serve(args: argparse.Namespace) -> None:
    port = protocol.number(0, 65_535)(args.port)
    store = Store(args.db, Secrets.read(args.key))
    with store.transaction() as tx:
        if tx.one("SELECT 1 FROM staff WHERE owner=1") is None:
            raise RuntimeError("请先设置首位管理员")
    with Server("127.0.0.1", port, Service(store)) as server:
        print(f"127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


def main() -> int:
    os.umask(0o077)
    args = parser().parse_args()
    if args.key.resolve() == args.db.resolve():
        print("数据库和密钥需要使用不同的文件", file=sys.stderr)
        return 1
    try:
        if args.command == "init":
            init(args)
        elif args.command == "serve":
            serve(args)
        else:
            key = Secrets.read(args.key)
            if args.command == "backup":
                result = archive.backup(Store(args.db, key), args.output)
            elif args.command == "inspect":
                result = archive.inspect(args.db, key)
            else:
                result = archive.restore(args.db, args.output, key, read_password(args))
            print(json.dumps(result, ensure_ascii=False))
    except KeyboardInterrupt:
        return 0
    except sqlite3.DatabaseError:
        print("数据库或备份无法读取", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, protocol.Problem) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
