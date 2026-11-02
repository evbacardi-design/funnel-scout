"""После сбоя/перезагрузки: сбросить «висящие» статусы, иначе панель скажет «Агент уже на этом вебинаре»,
а служба при старте попробует войти во все старые эфиры сразу (и переполнит память).

    python tools/reset_rooms.py          # показать, что будет сброшено
    python tools/reset_rooms.py --apply  # сбросить (запускать при ОСТАНОВЛЕННОЙ службе)

- комнаты starting/checkin/waiting/live/downloading → timeout (есть видео — помечается partial)
- расшифровки running → interrupted
- расписание: scheduled, начало которых было больше 2 ч назад → missed; recording/external старше 6 ч → timeout
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))  # пакет scout из корня проекта

import glob
import json
import sys
from datetime import datetime, timedelta

from scout.config import DATA_DIR, INVESTIGATIONS_DIR

apply = "--apply" in sys.argv
now = datetime.now()


def save(path, data):
    if apply:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


for p in glob.glob(str(INVESTIGATIONS_DIR / "*" / "webinar*" / "state.json")):
    d = json.load(open(p, encoding="utf-8"))
    if d.get("status") in ("starting", "checkin", "waiting", "live", "downloading"):
        print("комната → timeout:", p)
        d.update(status="timeout", note=d.get("note") or "Прервано перезапуском")
        if d.get("video"):
            d["partial"] = True
        save(p, d)
for p in glob.glob(str(INVESTIGATIONS_DIR / "*" / "webinar*" / "transcript_state.json")):
    d = json.load(open(p, encoding="utf-8"))
    if d.get("status") == "running":
        print("расшифровка → interrupted:", p)
        d["status"] = "interrupted"
        save(p, d)

reg = DATA_DIR / "webinars.json"
items = json.load(open(reg, encoding="utf-8")) if reg.exists() else []
for i in items:
    st = datetime.fromisoformat(i["start_at"]) if i.get("start_at") else None
    old = i["status"]
    if old == "scheduled" and st and now - st > timedelta(hours=2):
        i["status"] = "missed"
    elif old in ("recording", "external") and (not st or now - st > timedelta(hours=6)):
        i["status"] = "timeout"
    if i["status"] != old:
        print(f"расписание {old} → {i['status']}:", i.get("start_at"), i["inv"])
save(reg, items)
print("применено" if apply else "это просмотр — добавь --apply, чтобы сбросить")
