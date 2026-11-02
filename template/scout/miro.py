"""Схема воронки на доске Miro — путь клиента по шагам.

Одна доска «Воронки конкурентов», у каждой разведки — своя рамка (рамки идут слева направо).
В рамке слева — лендинг целиком (десктоп и мобильная версия), справа — путь клиента: каждый шаг отдельной
карточкой (сообщение бота с картинкой, письмо — как оно выглядит в почте, лид-магнит, эфир), между шагами —
таймер ⏱ «сколько прошло». Каждый день — с новой строки «📅 День N». Эфир — без скриншотов: цифры и ссылка на видео.

Рамка пересобирается целиком: id созданных элементов лежат в miro.json разведки, при пересборке их удаляем.
Ключ — MIRO_TOKEN в .env (приложение Miro с правами boards:read, boards:write).
"""
import html
import json
import logging
import math
import re
import struct
import subprocess
from urllib.parse import quote
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA_DIR, MIRO_TOKEN, PANEL_URL

log = logging.getLogger("scout.miro")

API = "https://api.miro.com/v2"
BOARD_FILE = DATA_DIR / "miro.json"
BOARD_NAME = "Воронки конкурентов"

KINDS = {  # вид шага: заголовок, цвет карточки
    "site": ("🌐 Лендинг", "#dbe8ff"), "form": ("📝 Заявка", "#dbe8ff"), "bot": ("🤖 Бот в Telegram", "#d6f0ff"),
    "channel": ("📢 Канал", "#d8f5ec"), "email": ("✉️ Письмо", "#fff3c4"), "magnet": ("🎁 Лид-магнит", "#efe4ff"),
    "webinar": ("🎥 Эфир", "#ffe0e0"), "offer": ("💰 Продажа", "#ffd9ef"),
}
OFFER_RX = re.compile(r"отдел продаж|оплат|скидк|рассрочк|тариф|места заканчиваются|последний день|дедлайн|спецуслов", re.I)

# Раскладка (в пикселях доски)
LAND_W, MOB_W = 760, 380            # лендинг: десктоп и мобильная версия столбиками
JOURNEY_X = 1320                    # начало пути клиента
CARD_W, TIMER = 560, 150            # карточка шага, кружок таймера
STEP_X = TIMER + 60 + CARD_W + 70   # шаг по горизонтали: таймер + карточка
FRAME_GAP = 2000                    # между рамками разных разведок
FONT = 20


# ---------- Шаги пути из папки разведки ----------

def _read(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _jsonl(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def _ts(s: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(s)
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


def _short(text: str, n: int) -> str:
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


CHANNEL_DAYS = 7  # основной канал автора (не созданный под запуск): посты за неделю до вступления и новые


def steps(d: Path) -> list[dict]:
    """Каждое касание — шаг: {ts, kind, title, text, link?, image?}. Время настоящее: дата письма,
    время сообщения бота, а не когда агент их разобрал."""
    from .magnets import is_payment
    out = []

    def add(ts, kind, title="", text="", **kw):
        if ts:
            out.append({"ts": ts, "kind": kind, "title": title, "text": text, **kw})

    events = _jsonl(d / "events.jsonl")
    links = _read(d / "landing" / "links.json") or {}
    joined, live_at = set(), []
    for e in events:
        ts = _ts(e["ts"])
        if e["channel"] == "landing" and e["kind"] == "visit":
            add(ts, "site", links.get("title", ""), "Клиент приходит на лендинг", link=links.get("final_url"))
        elif e["channel"] == "form" and e["kind"] == "submit":
            sub = _read(d / "form" / "submit.json") or {}
            tg = (sub.get("telegram") or {}).get("username")
            fields = ", ".join(k for k in (sub.get("filled") or {}) if len(k) < 40)
            add(ts, "form", "Оставил заявку", (f"Поля: {fields}\n" if fields else "") + (f"Дальше → бот @{tg}" if tg else ""))
        elif e["channel"] == "telegram" and e["kind"] == "subscribe" and e["summary"] not in joined:
            joined.add(e["summary"])
            add(ts, "channel", e["summary"].replace("Агент вступил в канал", "Вступил в канал").strip())
        elif e["channel"] == "webinar" and e["kind"] == "scheduled":
            when = re.search(r"начало ([\d.]+ [\d:]+)", e["summary"])
            add(ts, "webinar", f"Ссылка на эфир{' ' + when.group(1) if when else ''}", _short(e["summary"].split("—", 1)[-1], 200),
                src=e["summary"].rsplit("ссылка из", 1)[-1] if "ссылка из" in e["summary"] else "")
        elif e["channel"] == "webinar" and e["kind"] == "live":
            live_at.append(ts)
        elif e["channel"] == "webinar" and e["kind"] == "after_page":
            add(ts, "offer", "После эфира — страница продажи", e["summary"], link=e.get("url"),
                image=d / e["files"][0] if e.get("files") else None)

    # Каналы — ВСЕ посты из posts.jsonl (история канала на момент вступления + новые), полным текстом и с фото.
    # Альбом (несколько фото одним постом) — одна карточка
    # Канал запуска (создан под эфир — в истории есть самые первые посты) — весь; основной канал автора —
    # только неделя до вступления агента и дальше: старые посты к запуску не относятся
    subs = {e["summary"]: _ts(e["ts"]) for e in events if e["channel"] == "telegram" and e["kind"] == "subscribe"}
    done_ch = set()
    for pf in sorted((d / "magnets").glob("*/posts.jsonl")) if (d / "magnets").exists() else []:
        meta = _read(pf.parent / "meta.json") or {}
        title = meta.get("title", "")
        if (meta.get("chat_id") or title) in done_ch:  # один канал разными ссылками — одна лента
            continue
        done_ch.add(meta.get("chat_id") or title)
        posts = _jsonl(pf)
        joined_at = next((t for k, t in subs.items() if title and title in k), None)             or datetime.fromtimestamp(pf.parent.joinpath("meta.json").stat().st_mtime) if posts else None
        launch = any(p.get("id", 99) <= 5 for p in posts)
        cutoff = None if launch or meta.get("from_id") or not joined_at else joined_at - timedelta(days=CHANNEL_DAYS)
        last = None
        for post in posts:
            ts, text = _ts(post.get("ts", "")), (post.get("text") or "").strip()
            if cutoff and ts and ts < cutoff:
                continue
            media = post.get("media") or ""
            img = d / media if re.search(r"\.(jpe?g|png|webp)$", media, re.I) and (d / media).exists() else None
            if not text and not img and not post.get("note"):
                continue  # служебное («канал создан»)
            if last and not text and ts and last["ts"] and abs((ts - last["ts"]).total_seconds()) < 120:
                last["image"] = last.get("image") or img
                continue
            labels = [l for l in post.get("labels") or [] if l and not l.startswith("http")]
            body = text or post.get("note", "")
            if labels:
                body += "\n" + " ".join(f"[{l}]" for l in labels[:4])
            add(ts, "channel", f"Пост в канале «{title}»" if title else "Пост в канале", body.strip(), image=img, src=title)
            last = out[-1] if out and out[-1]["ts"] == ts else None

    for c in (_read(d / "persona.json") or {}).get("choices", []):
        add(_ts(c["ts"]), "form", "Развилка", f"«{_short(c['question'], 80)}»\n→ {_short(c['answer'], 120)}")

    for m in _jsonl(d / "telegram" / "messages.jsonl"):
        if m.get("from") != "bot":
            continue
        btns = [b["text"] for row in (m.get("buttons") or []) for b in row if b.get("text")]
        media = m.get("media") or {}
        kind, file = media.get("kind"), media.get("file")
        img = d / file if kind == "photo" and file else None
        text = (m.get("text") or "") + ("\n" + " ".join(f"[{b}]" for b in btns[:4]) if btns else "")
        # Кружок / видео / голосовое: подпись, кадр из видео и ссылка «смотреть» (файл в панели)
        title, link = "", None
        if file and kind in MEDIA_LABEL and (d / file).exists():
            # Кружок, отправленный обычным видео («Кружок перед эфиром.mp4», школа-T) — тоже кружок
            title = MEDIA_LABEL["video_note" if re.search("кружок|circle|video_note", file, re.I) else kind]
            link = f"{PANEL_URL}/files/{quote(d.name)}/{quote(file)}"
            img = _frame(d / file) if kind in ("video_note", "video") else None
        if not text.strip() and not img and not title:
            continue
        add(_ts(m["ts"]), "bot", title, text.strip(), image=img, link=link)  # полностью — без «…»

    for meta in sorted((d / "email").glob("*/meta.json")) if (d / "email").exists() else []:
        m = _read(meta) or {}
        subj = m.get("subject", "")
        kind = "offer" if re.match(r"(sales|sale|manager|zakaz|order)@", m.get("from", "")) else "email"
        add(_ts(m.get("date", "")), kind, ("💰 " if OFFER_RX.search(subj) else "") + subj,
            f"от {m.get('from_name') or m.get('from', '')}", email=meta.parent)

    got = {}
    for e in events:
        if e["channel"] == "magnet" and e["kind"] in ("page", "google", "file", "telegram"):
            got.setdefault(e["summary"].split(":", 1)[-1].strip(), _ts(e["ts"]))
    seen = set()
    for meta in sorted((d / "magnets").glob("*/meta.json")) if (d / "magnets").exists() else []:
        m = _read(meta) or {}
        title, url = m.get("title") or m.get("url", ""), m.get("final_url") or m.get("url", "")
        if not url or title in seen or m.get("kind") == "telegram":
            continue
        seen.add(title)
        ts = next((t for k, t in got.items() if k.startswith(title[:40]) or title.startswith(k[:40])), None) \
            or datetime.fromtimestamp(meta.stat().st_mtime)
        shot = meta.parent / "screenshot.png"
        add(ts, "offer" if is_payment(url) else "magnet", title,
            f"откуда: {m['source']}" if m.get("source") else "", link=url, image=shot if shot.exists() else None,
            src=m.get("source", ""))

    for o in _read(d / "offers.json") or []:
        add(_ts(o.get("ts", "")), "offer", "Ссылка на оплату", f"из {o.get('source', '')}", link=o.get("url"),
            src=o.get("source", ""))

    for st_file in sorted(d.glob("webinar*/state.json"), key=lambda f: (_read(f) or {}).get("started_at") or ""):
        st = _read(st_file) or {}
        if st.get("status") == "duplicate":
            continue
        an = _read(st_file.parent / "analysis.json") or {}
        lines = []
        if an.get("duration"):
            lines.append(f"Длительность: {int(an['duration'] // 3600)} ч {int(an['duration'] % 3600 // 60)} мин")
        if an.get("sales_start_ts"):
            lines.append(f"Продажа начинается с {an['sales_start_ts']}")
        if an.get("prices"):
            lines.append(f"Цен названо: {len(an['prices'])} (" + ", ".join(dict.fromkeys(p['price'] for p in an['prices']))[:120] + ")")
        if an.get("chat_total"):
            lines.append(f"Сообщений в чате: {an['chat_total']}")
        status = {"done": "записан", "no_video": "видео не поймано", "timeout": "не начался"}.get(st.get("status"), st.get("status", ""))
        start = _ts(st.get("live_at") or "") or next((t for t in live_at if t >= (_ts(st.get("started_at", "")) or t)), None)
        add(start or _ts(st.get("started_at") or ""), "webinar", f"Эфир — {status}", "\n".join(lines),
            link=st.get("drive_file") or st.get("room_url"))
    return sorted(out, key=lambda s: s["ts"])


def _plain_html(content: str) -> str:
    """Тот же текст без эмодзи и редких символов (только кириллица/латиница/цифры/знаки) — для Miro, который на
    некоторые тексты отвечает «Internal error»."""
    text = html.unescape(re.sub(r"</p>\s*<p>", "\n", re.sub(r"<(?!/?p>)[^>]+>", "", content)))
    text = re.sub(r"[^\w\s.,:;!?«»\"'()\-+–—%№/@#&=*]", "", text.replace("<p>", "").replace("</p>", ""))
    return "".join(f"<p>{html.escape(line.strip())}</p>" for line in text.split("\n") if line.strip()) or "<p>…</p>"


def _branch(s: dict, last_web: str | None) -> str:
    """Общее начало (лендинг, заявка) или ветка: bot — Telegram-бот, channel — Telegram-канал, mail — почта.
    Лид-магнит, оффер, ссылка на эфир — в ветку, откуда пришли (source: «@бот» / название канала / «письмо …»);
    сам эфир — в ветку последней ссылки на него."""
    k, src = s["kind"], (s.get("src") or "").strip()
    if k in ("site", "form"):
        return "trunk"
    if k in ("bot", "channel"):
        return k
    if s.get("email"):
        return "mail"
    if src:
        if re.search(r"письм|почт", src, re.I):
            return "mail"
        return "bot" if re.match(r"(бота\s+)?@", src) else "channel"
    return last_web or "mail"


def delta(a: datetime, b: datetime) -> str:
    m = int((b - a).total_seconds() // 60)
    if m < 1:
        return "сразу"
    if m < 60:
        return f"+{m} мин"
    h, m = divmod(m, 60)
    if h < 24:
        return f"+{h} ч {m} мин" if m else f"+{h} ч"
    dd, h = divmod(h, 24)
    return f"+{dd} д {h} ч" if h else f"+{dd} д"


# ---------- Картинки (ffmpeg — Pillow на сервере нет) ----------

def _dims(p: Path) -> tuple[int, int]:
    if p.suffix.lower() == ".png":
        w, h = struct.unpack(">II", p.read_bytes()[16:24])
        return w, h
    from .transcribe import _ffmpeg
    r = subprocess.run([_ffmpeg(), "-i", str(p)], capture_output=True, text=True, errors="replace")
    m = re.search(r", (\d{2,5})x(\d{2,5})", r.stderr)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


MEDIA_LABEL = {"video_note": "⭕ Кружок — смотреть по ссылке", "video": "🎬 Видео — смотреть по ссылке",
               "voice": "🎤 Голосовое — слушать по ссылке", "audio": "🎧 Аудио — слушать по ссылке"}


def _frame(video: Path) -> Path | None:
    """Кадр из видео (кружок бота) для карточки — кэш <видео>.frame.png рядом."""
    out = video.with_name(video.name + ".frame.png")
    if not out.exists():
        from .transcribe import _ffmpeg
        subprocess.run([_ffmpeg(), "-loglevel", "error", "-y", "-ss", "1", "-i", str(video), "-frames:v", "1",
                        "-vf", "scale=480:-2", str(out)], capture_output=True)
    return out if out.exists() and out.stat().st_size else None


def _png(src: Path, y: int, h: int, width: int) -> bytes | None:
    """Кусок картинки (с y, высотой h) в PNG шириной width."""
    from .transcribe import _ffmpeg
    r = subprocess.run([_ffmpeg(), "-loglevel", "error", "-i", str(src), "-vf", f"crop=iw:{h}:0:{y},scale={width}:-2",
                        "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True)
    return r.stdout if r.returncode == 0 and r.stdout else None


def _chunks(src: Path, width: int, chunk: int = 2400) -> list[tuple[bytes, int]]:
    """Длинный скриншот (лендинг во всю высоту) — кусками: Miro не берёт картинки в десятки тысяч пикселей."""
    w, h = _dims(src)
    if not w:
        return []
    chunk = int(chunk * w / 1440)  # мобильный скриншот снят с плотностью 3x — режем пропорционально
    out = []
    for y in range(0, h, chunk):
        part = min(chunk, h - y)
        if part < 20:
            break
        if png := _png(src, y, part, width):
            out.append((png, round(part * width / w)))
    return out


def _email_png(email_dir: Path) -> Path | None:
    """Письмо, как оно выглядит в почте: body.html → скриншот целиком (кэш full.png)."""
    out = email_dir / "full.png"
    if out.exists():
        return out
    body = email_dir / "body.html"
    if not body.exists():
        return None
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page(viewport={"width": 640, "height": 900})
            page.set_content(body.read_text(encoding="utf-8", errors="replace"), wait_until="load", timeout=30_000)
            page.wait_for_timeout(1500)
            page.screenshot(path=str(out), full_page=True)  # письмо целиком
            b.close()
        return out
    except Exception as e:
        log.warning("Письмо %s не отрисовалось: %s", email_dir.name, e)
        return None


# ---------- Miro API ----------

def enabled() -> bool:
    return bool(MIRO_TOKEN)


def _api(method: str, path: str, body=None, raw: bytes | None = None, ctype: str = "application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    for attempt in range(5):
        req = urllib.request.Request(API + path, data=data, method=method, headers={
            "Authorization": f"Bearer {MIRO_TOKEN}", "Accept": "application/json", "Content-Type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                out = r.read()
                return json.loads(out) if out else {}
        except urllib.error.HTTPError as e:
            msg = e.read()
            if e.code == 429 and attempt < 4:  # лимит запросов — ждём и повторяем
                time.sleep(int(e.headers.get("Retry-After") or 10))
                continue
            if e.code >= 500 and attempt < 2:  # у Miro бывают разовые «Internal error» — повторяем
                time.sleep(3)
                continue
            if e.code == 403 and attempt < 2 and b"blocked" in msg:
                # Защита Miro (Cloudflare) иногда отбивает загрузку «You are blocked» — пауза и ещё раз
                time.sleep(20)
                continue
            if e.code == 404 and method == "DELETE":
                return {}
            raise RuntimeError(f"Miro {method} {path}: {e.code} {msg.decode('utf-8', 'replace')[:300]}") from None


def _board() -> dict:
    """Общая доска «Воронки конкурентов» (создаётся при первом вызове)."""
    b = _read(BOARD_FILE) or {}
    if b.get("id"):
        return b
    r = _api("POST", "/boards", {"name": BOARD_NAME, "description": "Схемы воронок, которые прошёл Разведчик",
                                 "policy": {"sharingPolicy": {"access": "private", "teamAccess": "edit"}}})
    b = {"id": r["id"], "link": r.get("viewLink", ""), "slots": {}}
    BOARD_FILE.write_text(json.dumps(b, ensure_ascii=False, indent=2), encoding="utf-8")
    return b


def _text_h(text: str, width: int, font: int = FONT) -> int:
    """Высота текста в карточке — по числу строк (символов в строке ≈ ширина / (0,52 · кегль))."""
    per = max(10, int(width / (font * 0.52)))
    lines = sum(max(1, math.ceil(len(p) / per)) for p in text.split("\n"))
    return int(lines * font * 1.5)


def _place(b: dict, name: str, width: float) -> float:
    """Левый край рамки разведки: своё место, если рамка в него влезает, иначе — правее всех рамок на доске."""
    frames = {k: v for k, v in b.get("frames", {}).items()}
    mine = frames.get(name)
    others = [v for k, v in frames.items() if k != name]
    if mine and not any(mine["x"] < o["x"] < mine["x"] + width + FRAME_GAP for o in others):
        x = mine["x"]
    else:
        x = max((o["x"] + o["w"] + FRAME_GAP for o in others), default=0)
    b.setdefault("frames", {})[name] = {"x": x, "w": width}
    b.pop("slots", None)
    BOARD_FILE.write_text(json.dumps(b, ensure_ascii=False, indent=2), encoding="utf-8")
    return x


async def refresh_loop():
    """Раз в час пересобирает схемы, в которых появились новые касания (кнопки «обновить» в панели нет)."""
    import asyncio
    from .config import INVESTIGATIONS_DIR
    while enabled():
        await asyncio.sleep(3600)
        for f in INVESTIGATIONS_DIR.glob("*/miro.json"):
            m = _read(f) or {}
            ev = f.parent / "events.jsonl"
            if (m.get("link") and not m.get("building") and ev.exists()
                    and datetime.fromtimestamp(ev.stat().st_mtime) > (_ts(m.get("built", "")) or datetime.min)):
                try:
                    await asyncio.to_thread(build, f.parent)
                    log.info("Схема Miro обновлена: %s", f.parent.name)
                except Exception:
                    log.exception("Схема Miro %s не обновилась", f.parent.name)


def build_async(d: Path):
    """Собрать в фоне (минуты 3–5 — каждый элемент отдельным запросом); панель смотрит в miro.json."""
    mine = _read(d / "miro.json") or {}
    if mine.get("building"):
        return
    (d / "miro.json").write_text(json.dumps({**mine, "building": True, "error": ""}, ensure_ascii=False, indent=2), encoding="utf-8")

    def run():
        try:
            build(d)
        except Exception as e:
            log.exception("Схема Miro не собралась")
            cur = _read(d / "miro.json") or {}
            (d / "miro.json").write_text(json.dumps({**cur, "building": False, "error": str(e)[:300]}, ensure_ascii=False,
                                                    indent=2), encoding="utf-8")
    threading.Thread(target=run, daemon=True).start()


def build(d: Path) -> str:
    """Пересобрать рамку разведки на доске. Возвращает ссылку на рамку."""
    b = _board()
    bid = b["id"]
    mine = _read(d / "miro.json") or {}
    for item in mine.get("items", []):  # старая версия рамки — удаляем целиком
        _api("DELETE", f"/boards/{bid}/items/{item}")

    st = steps(d)
    links = _read(d / "landing" / "links.json") or {}
    meta = _read(d / "meta.json") or {}
    title = links.get("title") or meta.get("source_url", d.name)
    url = links.get("final_url") or meta.get("source_url", "")
    items, conns = [], []

    # Сначала всё раскладываем (координаты от левого верхнего угла рамки), потом рамка нужного размера и элементы
    plan = []  # (вид, тело запроса, x, y, w, h) или ("image", png, x, y, w, h)
    plan.append(("texts", {"data": {"content": f"<p><strong>{html.escape(title)}</strong></p>"}, "style": {"fontSize": "64"}},
                 40, 50, 2600, 100))
    days = (st[-1]["ts"].date() - st[0]["ts"].date()).days + 1 if st else 0
    count = lambda *k: sum(1 for s in st if s["kind"] in k)
    plan.append(("texts", {"data": {"content": f'<p><a href="{html.escape(url)}">{html.escape(url)}</a></p>'
                                    f"<p>Путь клиента за {days} дн.: шагов — {len(st)}, сообщений бота — {count('bot')}, "
                                    f"писем — {count('email', 'offer')}, лид-магнитов — {count('magnet')}, эфиров — {count('webinar')}"
                                    f" · схема от {datetime.now():%d.%m %H:%M}</p>"}, "style": {"fontSize": "30"}},
                 40, 170, 2600, 100))

    # Лендинг целиком: десктоп и мобильная версия столбиками
    y_land = 340
    bottom = y_land
    for src, x, w, label in ((d / "landing" / "desktop.png", 40, LAND_W, "Лендинг — компьютер"),
                             (d / "landing" / "mobile.png", 40 + LAND_W + 60, MOB_W, "Телефон")):
        if not src.exists():
            continue
        plan.append(("texts", {"data": {"content": f"<p><strong>{label}</strong></p>"}, "style": {"fontSize": "32"}},
                     x, y_land, w, 60))
        y = y_land + 80
        for png, h in _chunks(src, w):
            plan.append(("image", png, x, y, w, h))
            y += h
        bottom = max(bottom, y)

    # Путь клиента: общее начало (лендинг → развилки → заявка) столбиком, дальше три ветки — бот, канал, почта. Каждая ветка — одна линия слева направо, без переносов: стрелки не пересекаются; таймеры — внутри ветки
    groups, last_web = {"trunk": [], "bot": [], "channel": [], "mail": []}, None
    for s in st:
        br = _branch(s, last_web)
        if s["kind"] == "webinar" and s.get("src"):
            last_web = br
        groups[br].append(s)
    day0 = st[0]["ts"].date() if st else None
    arrows = []  # пары индексов в plan: от — к

    def timer(text: str, x: float, y: float) -> int:
        plan.append(("shapes", {"data": {"shape": "circle", "content": f"<p>⏱</p><p><strong>{text}</strong></p>"},
                                "style": {"fillColor": "#fff4d6", "borderColor": "#e0a800", "borderWidth": "3", "fontSize": "22",
                                          "textAlign": "center", "textAlignVertical": "middle"}}, x, y, TIMER, TIMER))
        return len(plan) - 1

    def card(s: dict, x: float, y: float) -> tuple[int, int]:
        head, color = KINDS[s["kind"]]
        body = [f"<p><strong>{head} · {s['ts']:%d.%m %H:%M}</strong></p>"]
        if s["title"]:
            body.append(f"<p><strong>{html.escape(_short(s['title'], 140))}</strong></p>")
        for para in (s["text"] or "").split("\n"):
            if para.strip():
                body.append(f"<p>{html.escape(para.strip())}</p>")
        if s.get("link"):
            label = "▶ смотреть ↗" if s["title"] in MEDIA_LABEL.values() else "открыть ↗"
            body.append(f'<p><a href="{html.escape(s["link"])}">{label}</a></p>')
        text = "\n".join([head, s["title"] or ""] + (s["text"] or "").split("\n") + (["открыть"] if s.get("link") else []))
        h = _text_h(text, CARD_W - 40) + 50
        plan.append(("shapes", {"data": {"shape": "round_rectangle", "content": "".join(body)},
                                "style": {"fillColor": color, "borderColor": "#9a9a95", "borderWidth": "2", "fontSize": str(FONT),
                                          "textAlign": "left", "textAlignVertical": "top"}}, x, y, CARD_W, h))
        idx, total = len(plan) - 1, h
        # Картинка шага: письмо как в почте, фото из бота, страница лид-магнита
        img = _email_png(s["email"]) if s.get("email") else s.get("image")
        if img and Path(img).exists():
            w0, h0 = _dims(Path(img))
            if w0 and s["kind"] in ("magnet", "offer") and not s.get("email"):
                # Страница лид-магнита — только первый экран (вся страница есть в папке разведки)
                src_h = min(h0, int(w0 * 1.2))
                if png := _png(Path(img), 0, src_h, CARD_W):
                    ih = round(src_h * CARD_W / w0)
                    plan.append(("image", png, x, y + h + 15, CARD_W, ih))
                    total += 15 + ih
            elif w0:
                # Письмо и картинка из бота — целиком; длинное письмо кусками столбиком (Miro не берёт огромные картинки)
                iy = y + h + 15
                for png, ih in _chunks(Path(img), CARD_W):
                    plan.append(("image", png, x, iy, CARD_W, ih))
                    iy += ih
                total = iy - y
        return idx, total

    # Общее начало — столбиком
    y, prev, prev_ts, prev_t = 340, None, None, None
    for s in groups["trunk"]:
        if prev is not None:
            prev_t = timer(delta(prev_ts, s["ts"]), JOURNEY_X + (CARD_W - TIMER) / 2, y)
            arrows.append((prev, prev_t))
            y += TIMER + 40
        c, h = card(s, JOURNEY_X, y)
        if prev is not None:
            arrows.append((prev_t, c))
        prev, prev_ts, y = c, s["ts"], y + h + 40
    trunk_end, trunk_ts = prev, prev_ts
    bottom = max(bottom, y)

    # Ветки — друг под другом
    bx = JOURNEY_X + CARD_W + 220
    band_y, right = 340, bx
    for key, label in (("bot", "🤖 Ветка Telegram-бот"), ("channel", "📢 Ветка Telegram-канал"),
                       ("mail", "✉️ Ветка Почта — письма")):
        if not groups[key]:
            continue
        plan.append(("texts", {"data": {"content": f"<p><strong>{label}</strong></p>"}, "style": {"fontSize": "52"}},
                     bx, band_y, 2000, 90))
        cards_y, x, row_h, cur_day = band_y + 200, bx, 0, None
        prev, prev_ts = trunk_end, trunk_ts
        for s in groups[key]:
            if s["ts"].date() != cur_day:
                cur_day = s["ts"].date()
                plan.append(("texts", {"data": {"content": f"<p><strong>📅 День {(cur_day - day0).days + 1} · {cur_day:%d.%m}</strong></p>"},
                                       "style": {"fontSize": "36"}}, x, band_y + 110, CARD_W + TIMER, 70))
            t = None
            if prev is not None:
                t = timer(delta(prev_ts, s["ts"]), x, cards_y + 40)
                arrows.append((prev, t))
            c, h = card(s, x + TIMER + 60, cards_y)
            if t is not None:
                arrows.append((t, c))
            prev, prev_ts, row_h = c, s["ts"], max(row_h, h)
            x += STEP_X
        right = max(right, x, bx + 2000)  # подпись ветки шириной 2000 — в ветке с одной карточкой она шире карточек
        band_y = cards_y + row_h + 300
    bottom = max(bottom, band_y)

    width = max(right + 100, 2800)
    height = bottom + 120
    frame = _api("POST", f"/boards/{bid}/frames", {
        "data": {"title": f"{title} — {d.name[:10]}", "format": "custom", "type": "freeform"},
        "style": {"fillColor": "#ffffff"},
        "position": {"x": _place(b, d.name, width) + width / 2, "y": height / 2, "origin": "center"},
        "geometry": {"width": width, "height": height}})
    fid = frame["id"]
    items.append(fid)

    # Созданное записываем сразу: упадёт посередине — следующая пересборка удалит и эти элементы, мусора не останется
    save = lambda: (d / "miro.json").write_text(json.dumps({**(_read(d / "miro.json") or {}), "items": conns + items[::-1]},
                                                           ensure_ascii=False, indent=2), encoding="utf-8")
    save()
    ids = []
    for n, (kind, body, x, y, w, h) in enumerate(plan):
        if kind == "image":
            ids.append(_upload_image(bid, body, fid, x, y, w, h))
        else:
            body = {**body, "position": {"x": x + w / 2, "y": y + h / 2, "origin": "center"}, "parent": {"id": fid},
                    "geometry": {"width": w, **({"height": h} if kind == "shapes" else {})}}
            try:
                ids.append(_api("POST", f"/boards/{bid}/{kind}", body)["id"])
            except RuntimeError as e:
                # Miro отвечает «Internal error» на некоторые тексты (редкие символы, эмодзи) — пробуем упрощённый текст
                if " 500 " not in str(e) or "content" not in body.get("data", {}):
                    raise
                log.warning("Miro не принял элемент %s, упрощаю текст: %s", n, body["data"]["content"][:200])
                body["data"] = {**body["data"], "content": _plain_html(body["data"]["content"])}
                ids.append(_api("POST", f"/boards/{bid}/{kind}", body)["id"])
        items.append(ids[-1])
        if n % 20 == 0:
            save()
    save()

    # Стрелки: карточка → таймер → следующая карточка (внутри ветки и от общего начала к первым шагам веток)
    arrow = {"strokeColor": "#5a5a55", "strokeWidth": "3", "endStrokeCap": "arrow"}
    for a, z in arrows:
        c = _api("POST", f"/boards/{bid}/connectors", {
            "startItem": {"id": ids[a]}, "endItem": {"id": ids[z]}, "shape": "elbowed", "style": arrow})
        conns.append(c["id"])
    save()

    link = f"https://miro.com/app/board/{bid}/?moveToWidget={fid}"
    (d / "miro.json").write_text(json.dumps({"items": conns + items[::-1], "frame": fid, "link": link, "building": False,
                                             "error": "", "built": datetime.now().isoformat(timespec="seconds"),
                                             "steps": len(st)}, ensure_ascii=False, indent=2), encoding="utf-8")
    return link


def _upload_image(bid: str, png: bytes, parent: str, x: float, y: float, w: float, h: float) -> str:
    boundary = uuid.uuid4().hex
    data = json.dumps({"position": {"x": x + w / 2, "y": y + h / 2, "origin": "center"},
                       "geometry": {"width": w}, "parent": {"id": parent}}).encode()
    raw = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"\r\nContent-Type: application/json\r\n\r\n".encode()
           + data + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"resource\"; filename=\"img.png\"\r\n"
                    f"Content-Type: image/png\r\n\r\n".encode() + png + f"\r\n--{boundary}--\r\n".encode())
    try:
        return _api("POST", f"/boards/{bid}/images", raw=raw, ctype=f"multipart/form-data; boundary={boundary}")["id"]
    except RuntimeError as e:
        if " 403 " not in str(e):
            raise
    # Защита Miro отбивает именно эти байты (школа-C 26.10) — пробуем JPEG, иначе карточка-заглушка вместо картинки
    from .transcribe import _ffmpeg
    jpg = subprocess.run([_ffmpeg(), "-loglevel", "error", "-i", "-", "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                         input=png, capture_output=True).stdout
    if jpg:
        raw = raw.replace(b'filename="img.png"\r\nContent-Type: image/png', b'filename="img.jpg"\r\nContent-Type: image/jpeg') \
            .replace(png, jpg)
        try:
            return _api("POST", f"/boards/{bid}/images", raw=raw, ctype=f"multipart/form-data; boundary={boundary}")["id"]
        except RuntimeError as e:
            log.warning("Miro не принял картинку и в JPEG: %s", str(e)[:120])
    return _api("POST", f"/boards/{bid}/shapes", {
        "data": {"shape": "rectangle", "content": "<p>картинка не загрузилась в Miro — она есть в панели</p>"},
        "style": {"fillColor": "#eeeeee", "fontSize": "18"}, "parent": {"id": parent},
        "position": {"x": x + w / 2, "y": y + min(h, 200) / 2, "origin": "center"},
        "geometry": {"width": w, "height": min(h, 200)}})["id"]
