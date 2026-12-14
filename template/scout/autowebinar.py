"""Автозапись эфиров: ссылка на вебинар пришла в бота или на почту → агент сам приходит к началу и пишет.

- распознаём ссылку на эфир: известные платформы комнат или текст кнопки/ссылки «эфир», «войти», …
- ищем время начала в тексте сообщения («сегодня в 19:00», «завтра в 13:00 по Москве», «23 октября в 13:00»)
- если до начала больше 20 минут — ждём и заходим за 10 минут до старта, иначе — сразу
- одна и та же ссылка в разведке записывается один раз (боты шлют её в 3–5 напоминаниях)
- расписание хранится в data/webinars.json и переживает перезапуск агента
"""
import asyncio
import contextlib
import json
import logging
import re
from datetime import datetime, timedelta

from .config import DATA_DIR, INVESTIGATIONS_DIR
from .investigation import DEFAULT_OWNER, Investigation, normalize_url, owner_of, shared_with
from .landing import classify
from .magnets import is_payment

log = logging.getLogger("scout.autowebinar")

REGISTRY = DATA_DIR / "webinars.json"
MAX_PARALLEL = 3  # Chrome на эфире ~1 ГБ памяти — больше трёх одновременно сервер не потянет
GUEST_MAX = 1  # комнат других участников на всех: только сверх этого места эфиры главного аккаунта не теснятся

# Адреса вебинарных комнат известных платформ
ROOM_URL = re.compile(
    r"bizon365\.ru/room|start\.bizon365\.ru/|/pl/webinar|events\.webinar\.ru|mts-link\.ru|(?<![\w-])webinar\.ru/"  # не школа-S / школа-S (школа)
    r"|zoom\.us/(j|w|s|wc)/\d|zoom\.us/(meeting|webinar)/register/"  # Zoom — запись экрана (zoom.py)
    r"|clickmeeting\.com|youtube\.com/live|youtube\.com/watch|youtu\.be/|rutube\.ru/(live|video)|vk\.com/video"
    r"|kinescope\.io|//webinar\.|/webinar/|/vhod|/room/|/live\b|/efir|/translation|/web/|/stream\b|/broadcast"
    r"|checkin\b|_checkin", re.I)  # GetCourse: страница входа на вебинар (школа-U/neuro-workshop_checkin)
# Слова в тексте кнопки/ссылки, по которым понятно, что это вход на эфир
# «Смотреть программу» / «войти в кабинет» — не эфир, поэтому «смотреть» и «войти» только вместе с эфиром
ENTER_WORDS = re.compile(r"эфир|вебинар|трансляц|лекци|мастер-?класс|повтор|подключиться|присоедин|в комнату|"
                         r"(войти|заходи\w*)\s+(на|в)\s+(эфир|вебинар|комнат|трансляц|урок)|"
                         r"смотреть\s+(эфир|повтор|трансляц|вебинар|лекци|урок|прямо)|начинаем|стартуем|\blive\b", re.I)
NOT_ROOM = re.compile(r"запис[иь]|за\s*\d+\s*₽|оплат|купить|тариф|отпис", re.I)  # «хочу запись за 990» — не эфир

MONTHS = {m: i for i, m in enumerate(["январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август",
                                      "сентябр", "октябр", "ноябр", "декабр"], 1)}

_rooms = {"main": 0, "vip": 0, "guest": 0}  # занятые комнаты: главный аккаунт / priority.json / другие участники
_room_free = asyncio.Condition()
PRIORITY = DATA_DIR / "priority.json"  # ["<папка разведки>", …] — эфиры этих разведок не ждут очереди


def is_priority(inv_name: str) -> bool:
    try:
        return inv_name in json.loads(PRIORITY.read_text(encoding="utf-8"))
    except Exception:
        return False


def is_main(inv_name: str) -> bool:
    """Разведка главного аккаунта (своя или копия чужой в его пространстве) — её эфиры важнее эфиров других участников."""
    return owner_of(INVESTIGATIONS_DIR / inv_name) == DEFAULT_OWNER or inv_name in shared_with(DEFAULT_OWNER)


def _can_enter(kind: str) -> bool:
    if kind == "vip":
        return True
    if kind == "main":  # комнаты других участников ему места не занимают
        return _rooms["main"] < MAX_PARALLEL
    return sum(_rooms.values()) < MAX_PARALLEL and _rooms["guest"] < GUEST_MAX


@contextlib.asynccontextmanager
async def _room_slot(inv_name: str):
    """Место в очереди комнат. Идущую запись никто не обрывает: эфир главного аккаунта заходит и при занятом месте
    участника (тогда комнат на одну больше MAX_PARALLEL), а участник ждёт, пока есть свободное место и нет другого участника."""
    kind = "vip" if is_priority(inv_name) else "main" if is_main(inv_name) else "guest"
    async with _room_free:
        await _room_free.wait_for(lambda: _can_enter(kind))
        _rooms[kind] += 1
    try:
        yield
    finally:
        async with _room_free:
            _rooms[kind] -= 1
            _room_free.notify_all()


_tasks: set[asyncio.Task] = set()


VIDEO_HOSTING = re.compile(r"youtube\.com|youtu\.be|rutube\.ru|vimeo\.com|vk\.com/video|vkvideo\.ru|dzen\.ru/video", re.I)
LIVE_WORDS = re.compile(r"эфир|трансляц|прям(ой|ая|ую)|вебинар|\blive\b|начинаем|стартуем|мы в эфире|подключайтесь", re.I)
# Трекер GetCourse /g/<id>/<hash>?u=/vaibcoding_day2_19 — сам адрес ни о чём не говорит, а подписи кнопок бывают
# любые («👉 Бегу смотреть», «Зайти и забрать схему»: школа-Z — день 2 так и не встал в расписание).
# Смотрим, куда ведёт трекер: страница дня марафона / входа на эфир + в сообщении зовут в эфир/комнату
GC_TRACKER = re.compile(r"/g/\d+/\w+")
ROOM_PAGE = re.compile(r"day_?\d|_checkin|webinar|efir|stream|translation|/live\b|/room\b|_web(?:_|\b)|/web/|enter_?\d",
                       re.I)  # …_web_19 (школа-E), fabrikaenter1_10 (школа-C)
COME_IN = re.compile(r"эфир|трансляц|вебинар|в комнат|заходи|старт\w*|начина\w*|прямо сейчас", re.I)


def _alive(item: dict) -> bool:
    """Комната эфира подаёт признаки жизни: её state.json обновлялся за 15 минут (комната пишет его каждые 5 с)."""
    import time
    # Отдельный заход, поставленный заранее: папки ещё нет, но эфир занят — иначе служба откроет вторую комнату 
    if item["status"] == "external" and item.get("start_at") \
            and datetime.now() < datetime.fromisoformat(item["start_at"]) + timedelta(minutes=15):
        return True
    st = INVESTIGATIONS_DIR / item["inv"] / (item.get("rel") or "-") / "state.json"
    try:
        return time.time() - st.stat().st_mtime < 900
    except OSError:
        return not item.get("rel")  # только что поставлен, папки ещё нет


def _tracker_room(url: str, context: str) -> bool:
    from urllib.parse import parse_qs, urlparse
    if not GC_TRACKER.search(url):
        return False
    target = parse_qs(urlparse(url).query).get("u", [""])[0]
    return bool(target and (ROOM_URL.search(target) or ROOM_PAGE.search(target.split("?")[0]))
                and COME_IN.search(context) and not re.search(r"анкет|опрос|бонус|подар", target, re.I))


def is_webinar_link(url: str, label: str = "", context: str = "") -> bool:
    if not url.startswith("http") or is_payment(url) or classify(url, "") == "telegram":
        return False
    if label and NOT_ROOM.search(label):
        return False
    # Ролик на YouTube/Rutube/… — это эфир, только если рядом говорят про эфир. Иначе это обычное видео в посте
    if VIDEO_HOSTING.search(url):
        return bool(LIVE_WORDS.search(f"{label} {context}"))
    return bool(ROOM_URL.search(url) or (label and ENTER_WORDS.search(label)) or _tracker_room(url, f"{label} {context}"))


def parse_start(text: str, now: datetime | None = None) -> datetime | None:
    """Время начала эфира из текста сообщения. Время сервера — московское, как в сообщениях школ."""
    now = now or datetime.now()
    t = text.lower()
    no_dates = re.sub(r"\b\d{1,2}\.\d{1,2}\.\d{2,4}\b", " ", t)  #.26 — дата, не время
    raw = re.findall(r"\b(\d{1,2}):(\d{2})\b", no_dates)
    raw += re.findall(r"\b(\d{1,2})\.(\d{2})\s*(?:мск|по\s*мск|по\s*москв)", no_dates)  # «13.00 мск»
    times = [(int(h), int(m)) for h, m in raw if int(h) < 24 and int(m) < 60]
    if not times:
        # «повтор в 19», «эфир в 13 мск» — час без минут, только рядом со словами про эфир
        hours = re.findall(r"(?:эфир|повтор|вебинар|трансляц|лекци|начал\w*|старт\w*|встречаемся)[^.!?\n]{0,25}?"
                           r"\bв\s+(\d{1,2})\b(?!\s*(?:год|лет|раз|дн|недел|месяц|%|₽|руб|тыс|[:.,]\d))", no_dates)
        times = [(int(h), 0) for h in hours if 7 <= int(h) <= 23]
    if not times:
        return None
    day = now.date()
    if d := re.search(r"(\d{1,2})\s+(январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр)", t):
        mon = MONTHS["ма" if d.group(2).startswith("ма") else d.group(2)]
        try:
            day = day.replace(month=mon, day=int(d.group(1)))
        except ValueError:
            pass
    elif d := re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.\d{2,4})?\b", t):
        try:
            day = day.replace(month=int(d.group(2)), day=int(d.group(1)))
        except ValueError:
            pass
    elif "послезавтра" in t:
        day += timedelta(days=2)
    elif "завтра" in t:
        day += timedelta(days=1)
    explicit_day = bool(re.search(r"сегодня|завтра|\d{1,2}\s+(январ|феврал|март|апрел|ма[яй]|июн|июл|август|"
                                  r"сентябр|октябр|ноябр|декабр)|\b\d{1,2}\.\d{1,2}\b", t))
    cands = []
    for hh, mm in times:
        start = datetime.combine(day, datetime.min.time()).replace(hour=hh, minute=mm)
        if start < now - timedelta(minutes=30) and not explicit_day:
            start += timedelta(days=1)  # «в 19:00» без даты, а 19:00 уже прошло — значит, завтра
        cands.append(start)
    # Несколько времён («повтор в 12:00 и 19:00») — ближайшее ещё не прошедшее, иначе последнее
    upcoming = sorted(c for c in cands if c >= now - timedelta(minutes=30))
    return upcoming[0] if upcoming else max(cands)


def _load() -> list[dict]:
    return json.loads(REGISTRY.read_text(encoding="utf-8")) if REGISTRY.exists() else []


def _save(items: list[dict]):
    REGISTRY.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _next_rel(inv: Investigation) -> str:
    """Следующий номер после самого большого: дырку от удалённого эфира не занимаем — иначе новый эфир
    встанет «Вебинаром 1» раньше уже записанных."""
    nums = [int(p.parent.name.split("_")[1]) if "_" in p.parent.name else 1
            for p in inv.path.glob("webinar*/state.json") if re.fullmatch(r"webinar(_\d+)?", p.parent.name)]
    # Номера, занятые в расписании, но ещё без папки (отдельный заход ждёт начала): не занимать ту же папку
    nums += [int(i["rel"].split("_")[1]) for i in _load() if i["inv"] == inv.path.name
             and i["status"] in ("scheduled", "recording", "external") and re.fullmatch(r"webinar_\d+", i.get("rel") or "")]
    n = max(nums, default=0) + 1
    return "webinar" if n == 1 else f"webinar_{n}"


def schedule(inv: Investigation, url: str, context: str = "", source: str = "",
             sent_at: datetime | None = None) -> dict | None:
    """Поставить эфир в расписание (если эту ссылку в разведке ещё не записывали).
    sent_at — когда пришло сообщение: по нему отсекаем старые анонсы из истории бота."""
    items = _load()
    # Комната = адрес без параметров: в ссылках из разных писем по-разному закодированы имя/почта/метки
    from urllib.parse import urlparse
    u = urlparse(url)
    key = f"{(u.hostname or '').removeprefix('www.')}{u.path.rstrip('/')}"
    # Одно YouTube-видео по разным ссылкам (youtube.com/watch?v=X, youtu.be/X) — одна запись
    if yt := re.search(r"(?:youtu\.be/|[?&]v=|/live/|/embed/|/shorts/)([\w-]{11})", url):
        key = f"youtube:{yt.group(1)}"
    if any(i["inv"] == inv.path.name and i["key"] == key for i in items):
        return None
    now = datetime.now()
    sent = sent_at.astimezone().replace(tzinfo=None) if sent_at and sent_at.tzinfo else (sent_at or now)
    start = parse_start(context, sent)
    if (start and now - start > timedelta(hours=3)) or (not start and now - sent > timedelta(hours=6)):
        log.info("Пропускаю старую ссылку на эфир %s (%s)", url, start or sent)
        return None
    # Повтор заранее не отбрасываем: в марафоне «повтор» бывает у дня, который не записался. Агент зайдёт
    # и сверит ролик с записанными (webinar.video_key) — то же видео → duplicate, выходит сразу
    if REPEAT_RX.search(context) and has_recorded_video(inv):
        inv.log_event("webinar", "repeat_check", f"Ссылка на повтор эфира ({source}) — зайду и сверю: если это видео "
                      "уже записано, сразу выйду", url=url)
    # Слот, на который агент записался в форме («12:00 / 19:00 мск»): если в сообщении нет времени — берём его
    reg = registered_slot(inv, sent)
    if not start and reg:
        start = reg
    # «Мы уже в эфире, а вы где?» каждые 20 минут без времени (школа-B) — агент уже в комнате этой воронки
    # Только живая комната: зависшая (школа-L — вход повис в 16:02) не должна глушить ссылки на эфир в 19:00
    if not start and (busy := next((i for i in items if i["inv"] == inv.path.name
                                    and i["status"] in ("recording", "external") and _alive(i)), None)):
        log.info("Агент уже на эфире %s — ссылку без времени %s не ставлю", busy["url"], url)
        return None
    # Школа шлёт несколько писем на один эфир, и в каждом своя ссылка-трекер (/g/…): одна разведка + то же
    # время начала = тот же эфир, второй раз не ставим
    if start and (same := _same_event(items, inv.path.name, start.isoformat(timespec="minutes"))):
        log.info("Эфир %s уже стоит в расписании (%s) — %s не ставлю", start, same["url"], url)
        return None
    item = {"inv": inv.path.name, "url": url, "key": key, "source": source, "status": "scheduled",
            "found_at": datetime.now().isoformat(timespec="seconds"),
            "start_at": start.isoformat(timespec="minutes") if start else None,
            "registered_slot": reg.strftime("%H:%M") if reg else None,
            "slots": [reg.strftime("%H:%M")] if reg else ([start.strftime("%H:%M")] if start else []),
            "repeat": 2}  # автовебинар крутится каждый день — без видео пробуем ещё 2 следующих слота
    items.append(item)
    _save(items)
    when = f"начало {start:%d.%m %H:%M}" if start else "время не указано — заходим сразу"
    timing = ""
    if start:
        lead = round((start - sent).total_seconds() / 60)
        timing = (f"; ссылка пришла за {lead} мин до начала" if lead > 0 else
                  f"; ссылка пришла через {-lead} мин после начала" if lead < 0 else "; ссылка пришла к самому началу")
    reg_note = f"; регистрация была на {reg:%H:%M}" if reg else ""
    inv.log_event("webinar", "scheduled", f"Автозапись эфира поставлена ({when}{reg_note}{timing}) — ссылка из {source}",
                  url=url, registered_slot=item["registered_slot"])
    _launch(item)
    return item


def _same_event(items: list[dict], inv_name: str, start_at: str, exclude: str = "",
                statuses: tuple = ("scheduled", "recording", "done", "external")) -> dict | None:
    # С допуском: таймер комнаты даёт 10:59, а заход стоит на 11:00 — это один эфир
    at = datetime.fromisoformat(start_at)
    return next((i for i in items if i["inv"] == inv_name and i.get("start_at") and i["key"] != exclude
                 and abs(datetime.fromisoformat(i["start_at"]) - at) <= timedelta(minutes=30)
                 and i["status"] in statuses), None)


def _launch(item: dict):
    task = asyncio.create_task(_run(item))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _update(item: dict, **kw):
    items = _load()
    for i in items:
        if i["inv"] == item["inv"] and i["key"] == item["key"]:
            i.update(kw)
    _save(items)
    item.update(kw)


async def _run(item: dict):
    from .webinar import attend
    inv = Investigation(INVESTIGATIONS_DIR / item["inv"])
    start = datetime.fromisoformat(item["start_at"]) if item.get("start_at") else None
    now = datetime.now()
    if start and start - now > timedelta(minutes=20):
        wait = (start - timedelta(minutes=10) - now).total_seconds()
        log.info("Эфир %s в %s — жду %.0f мин", item["url"], start, wait / 60)
        await asyncio.sleep(wait)
    # Сидим в комнате до конца эфира: при известном старте — 4,5 часа после него, иначе 6 часов
    hours = ((start - datetime.now()).total_seconds() / 3600 + 4.5) if start else 6
    # Важные разведки (data/priority.json) — вне очереди; главный аккаунт — впереди других участников (_room_slot)
    async with _room_slot(item["inv"]):
        # Пока ждали очереди, тот же эфир уже записали/пишут по другой ссылке — не дублируем
        cur = next((i for i in _load() if i["inv"] == item["inv"] and i["key"] == item["key"]), item)
        if cur.get("status") == "cancelled" or (item.get("start_at") and _same_event(
                _load(), item["inv"], item["start_at"], exclude=item["key"], statuses=("recording", "done", "external"))):
            _update(item, status="duplicate")
            return
        # После перезапуска сервера возвращаемся в ту же папку, а не плодим webinar_2
        # и после раннего выхода по таймеру («начнётся через 13 часов») — тоже в ту же папку
        reuse = cur.get("status") == "recording" or cur.get("came_early")
        rel = item["rel"] if reuse and item.get("rel") else _next_rel(inv)
        _update(item, status="recording", rel=rel, came_early=False)
        log.info("Автозапись: захожу на эфир %s (%s)", item["url"], inv.path.name)
        state = await attend(inv, item["url"], max(hours, 1), rel)
        _update(item, status=state.get("status", "done"))
    # Пришёл слишком рано — в комнате таймер до начала: возвращаемся за 10 минут, попытку не тратим
    if state.get("status") == "later" and state.get("later_at"):
        _update(item, status="scheduled", start_at=state["later_at"], came_early=True)
        _launch(item)
        return
    # Видео этого эфира есть (или в комнате оказался уже записанный ролик) — больше сюда не ходим.
    # Смотрим именно на этот эфир, а не на всю разведку: в марафоне день 1 записан, а день 2 мог сорваться
    if state.get("video") or state.get("duplicate_of") or item.get("repeat", 0) <= 0 or not item.get("slots"):
        return
    nxt = next_slot(item["slots"], datetime.now() + timedelta(minutes=30))
    _update(item, status="scheduled", start_at=nxt.isoformat(timespec="minutes"), repeat=item["repeat"] - 1)
    inv.log_event("webinar", "retry", f"Видео не записалось — автовебинар повторяется, приду снова {nxt:%d.%m в %H:%M}",
                  url=item["url"])
    _launch(item)


REPEAT_RX = re.compile(r"повтор|в записи|запись эфира|ещё раз покажу|еще раз покажу|для тех, кто (пропустил|не успел)|"
                       r"пропустили", re.I)


def has_recorded_video(inv: Investigation) -> bool:
    """В разведке уже есть записанное видео эфира (на сервере или на Google Диске)."""
    for st in inv.path.glob("webinar*/state.json"):
        try:
            s = json.loads(st.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (s.get("video") or s.get("video_on_drive")) and not s.get("partial"):
            return True
    return False


def next_slot(slots: list[str], after: datetime) -> datetime:
    """Ближайшее время из ежедневных слотов («13:00», «19:00») после указанного момента."""
    cands = []
    for d in range(0, 3):
        for s in slots:
            h, m = map(int, s.split(":"))
            t = datetime.combine(after.date() + timedelta(days=d), datetime.min.time()).replace(hour=h, minute=m)
            if t > after:
                cands.append(t)
    return min(cands)


def registered_slot(inv: Investigation, around: datetime) -> datetime | None:
    """Время слота, выбранного агентом в форме регистрации (persona.json), ближайшее после around."""
    p = inv.path / "persona.json"
    if not p.exists():
        return None
    for c in reversed(json.loads(p.read_text(encoding="utf-8")).get("choices", [])):
        if c.get("where") != "form":
            continue
        if m := re.search(r"\b(\d{1,2})[:.](\d{2})\b", str(c.get("answer", ""))):
            try:
                return next_slot([f"{int(m.group(1)):02d}:{m.group(2)}"], around - timedelta(minutes=30))
            except ValueError:
                return None
    return None


def schedule_manual(inv: Investigation, url: str, slots: list[str], repeat: int = 2, source: str = "панели") -> dict:
    """Автовебинар по известной ссылке на ежедневные слоты (например, повтор, который крутится каждый день)."""
    items = _load()
    from urllib.parse import urlparse
    u = urlparse(url)
    key = f"{(u.hostname or '').removeprefix('www.')}{u.path.rstrip('/')}"
    items = [i for i in items if not (i["inv"] == inv.path.name and i["key"] == key and i["status"] in ("scheduled",))]
    start = next_slot(slots, datetime.now() + timedelta(minutes=5))
    item = {"inv": inv.path.name, "url": url, "key": key, "source": source, "status": "scheduled",
            "found_at": datetime.now().isoformat(timespec="seconds"), "start_at": start.isoformat(timespec="minutes"),
            "registered_slot": None, "slots": slots, "repeat": repeat}
    items.append(item)
    _save(items)
    inv.log_event("webinar", "scheduled", f"Автовебинар поставлен на ежедневные слоты {', '.join(slots)} — "
                                          f"ближайший {start:%d.%m %H:%M}", url=url)
    _launch(item)
    return item


def resume_all():
    """После перезапуска агента: вернуть в работу запланированные и прерванные записи."""
    items = _load()
    now = datetime.now()
    for item in items:
        if item["status"] not in ("scheduled", "recording"):
            continue
        start = datetime.fromisoformat(item["start_at"]) if item.get("start_at") else None
        found = datetime.fromisoformat(item["found_at"])
        # Эфир уже давно прошёл — не возвращаемся
        if (start and now - start > timedelta(hours=4)) or (not start and now - found > timedelta(hours=6)):
            _update(item, status="missed")
            continue
        _launch(item)


def for_inv(name: str) -> list[dict]:
    return [i for i in _load() if i["inv"] == name]
