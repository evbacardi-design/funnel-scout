"""Запуск: python -m scout landing <ссылка>"""
import argparse
import sys

sys.stdout.reconfigure(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(prog="scout", description="Разведчик воронок")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("landing", help="Скачать лендинг и найти, куда он ведёт")
    p.add_argument("url")

    sub.add_parser("ui", help="Открыть панель в браузере")
    sub.add_parser("tg-login", help="Первый вход агента в Telegram")

    p = sub.add_parser("add-user", help="Добавить участника команды (печатает пароль)")
    p.add_argument("login")
    p.add_argument("name", help="Имя, которое видно в разведках")
    p.add_argument("--space", default="", help="логин общего аккаунта, чьи разведки открывает этот вход (team1 → team)")

    p = sub.add_parser("transcribe", help="Расшифровать вебинар разведки")
    p.add_argument("investigation", help="папка разведки (имя в data/investigations)")

    args = parser.parse_args()

    if args.command == "add-user":
        from .web.auth import add_user
        password = add_user(args.login.strip().lower(), args.name, args.space.strip().lower())
        print(f"Участник добавлен: {args.name}\n  логин:  {args.login.strip().lower()}\n  пароль: {password}")

    if args.command == "transcribe":
        import asyncio
        from .agent import setup_logging
        from .config import INVESTIGATIONS_DIR
        from .investigation import Investigation
        from .webinar import transcribe_inv
        setup_logging()
        asyncio.run(transcribe_inv(Investigation(INVESTIGATIONS_DIR / args.investigation)))

    if args.command == "tg-login":
        import asyncio
        from .telegram_agent import login
        asyncio.run(login())

    if args.command == "ui":
        from .web.app import serve
        serve()

    if args.command == "landing":
        from . import landing
        inv = landing.run(args.url)
        print((inv.path / "landing" / "summary.md").read_text(encoding="utf-8"))
        print(f"Все материалы: {inv.path}")


if __name__ == "__main__":
    main()
