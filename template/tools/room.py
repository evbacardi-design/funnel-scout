"""Отдельный заход на важный эфир — вне очереди службы (её комнат не больше autowebinar.MAX_PARALLEL).

    python tools/room.py <папка разведки> <url входа> <webinar_N> <часы> [начало ГГГГ-ММ-ДДTЧЧ:ММ]

Запускать от пользователя службы, из корня проекта, лучше таймером systemd в общем срезе памяти:
    systemd-run --unit=scout-<имя> --on-calendar="2026-11-03 18:50:00" --slice=scout.slice --uid=scout \
      --setenv=HOME=/home/scout --working-directory=/opt/scout \
      -p StandardOutput=append:/opt/scout/data/room-<имя>.log -p StandardError=append:/opt/scout/data/room-<имя>.log \
      /opt/scout/.venv/bin/python tools/room.py <папка> "<url>" webinar_5 3 2026-11-03T19:00
Таймеры systemd-run не переживают перезагрузку сервера — после ребута поставить заново.

В расписании службы пишется строка со статусом external: пока заход идёт, служба не ставит дубли по ссылкам
без времени на эту же воронку. После эфира видео встаёт в ночную расшифровку (флаг night_transcribe).
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))  # пакет scout из корня проекта

import asyncio
import logging
import sys
from datetime import datetime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

from scout import autowebinar as aw, webinar  # noqa: E402
from scout.config import INVESTIGATIONS_DIR  # noqa: E402
from scout.investigation import Investigation  # noqa: E402

name, url, rel, hours = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
start = sys.argv[5] if len(sys.argv) > 5 else None
inv = Investigation(INVESTIGATIONS_DIR / name)
item = {"inv": name, "url": url, "key": f"external:{rel}:{datetime.now():%Y%m%d%H%M}", "source": "отдельный заход",
        "status": "external", "found_at": datetime.now().isoformat(timespec="seconds"), "start_at": start,
        "registered_slot": None, "slots": [], "repeat": 0, "rel": rel}
items = aw._load()
items.append(item)
aw._save(items)


async def main():
    if start:  # ждём до старта минус 10 минут
        wait = (datetime.fromisoformat(start) - datetime.now()).total_seconds() - 600
        if wait > 0:
            await asyncio.sleep(wait)
    st = await webinar.attend(inv, url, hours, rel)
    aw._update(item, status=st.get("status", "done"))
    if webinar._bg:  # фоновые задачи (если есть) — дождаться, иначе asyncio.run их оборвёт
        await asyncio.gather(*webinar._bg, return_exceptions=True)
    return st

st = asyncio.run(main())
print("итог", st.get("status"), st.get("video"), flush=True)
