"""Чат вебинара: собираем сообщения из всего, что комната присылает браузеру.

Источники (сырые, пишет Recorder в папку эфира):
- events.jsonl — Server-Sent Events комнаты (своя платформа школа-M: тип «msg»)
- ws.jsonl     — кадры WebSocket (Bizon365 и большинство вебинарных комнат)
- xhr.jsonl    — JSON-ответы на опросы сервера (GetCourse и др.)

Платформы разные, поэтому разбор общий: в любом JSON ищем объекты, у которых есть текст и автор
(«t/text/message…» + «a/author/name…»). Результат — chat.json (для панели) и chat.txt (читать глазами).
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

TEXT_KEYS = ("t", "text", "message", "msg", "body", "content", "comment", "mess")
AUTHOR_KEYS = ("a", "author", "name", "user_name", "userName", "username", "nick", "nickname", "sender", "from", "user",
               "fio")
TIME_KEYS = ("at", "time", "created_at", "created", "ts", "date", "timestamp", "dt")
STAFF_KEYS = ("staff", "is_admin", "admin", "moderator", "is_moderator", "role", "isWorker", "is_worker")  # isWorker — GetCourse


def _author(v) -> str:
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, dict):
        for k in ("name", "first_name", "nick", "username", "fio", "display_name"):
            if isinstance(v.get(k), str):
                return v[k].strip()
    return ""


def _time(v) -> str | None:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
            x = float(v)
            x = x / 1000 if x > 1e12 else x
            return datetime.fromtimestamp(x, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    except Exception:
        return None


def extract(obj, recv_ts: float | None = None, out: list | None = None) -> list[dict]:
    """Все «сообщения чата» внутри произвольного JSON."""
    out = [] if out is None else out
    if isinstance(obj, list):
        # Bizon365: сообщение — простой список ["message", автор, текст, роль, id, время в мс, …], без имён полей
        if len(obj) >= 6 and obj[0] == "message" and isinstance(obj[1], str) and isinstance(obj[2], str):
            if obj[2].strip() and len(obj[2]) < 3000:
                out.append({"ts": _time(obj[5]), "author": obj[1].replace("+", " ").strip(), "text": obj[2].strip(),
                            "staff": obj[3] not in ("guest", "user", "viewer", "")})
            return out
        for x in obj:
            extract(x, recv_ts, out)
    elif isinstance(obj, dict):
        text = next((obj[k] for k in TEXT_KEYS if isinstance(obj.get(k), str) and obj[k].strip()), None)
        author = next((_author(obj[k]) for k in AUTHOR_KEYS if k in obj and _author(obj[k])), "")
        if text and author and len(text) < 3000 and len(author) < 120:
            ts = next((_time(obj[k]) for k in TIME_KEYS if obj.get(k) is not None and _time(obj[k])), None)
            if not ts and recv_ts:
                ts = datetime.fromtimestamp(recv_ts / 1000 if recv_ts > 1e12 else recv_ts).astimezone().isoformat(timespec="seconds")
            staff = any(bool(obj.get(k)) and obj.get(k) not in ("user", "viewer", "guest") for k in STAFF_KEYS)
            out.append({"ts": ts, "author": author, "text": text.strip(), "staff": staff})
        else:
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    extract(v, recv_ts, out)
    return out


def _payload(raw: str):
    """JSON из кадра: socket.io шлёт «42["message",{…}]», SSE — чистый JSON."""
    raw = raw.strip()
    m = re.match(r"^\d+(?=[\[{])", raw)
    if m:
        raw = raw[m.end():]
    try:
        return json.loads(raw)
    except Exception:
        return None


def build(webinar_dir: Path, live_start: str | None = None) -> int:
    """Собрать chat.json/chat.txt из сырых записей комнаты. Возвращает число сообщений."""
    msgs = []
    for name in ("events.jsonl", "ws.jsonl", "xhr.jsonl"):
        p = webinar_dir / name
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            data = _payload(rec.get("data", "")) if isinstance(rec.get("data"), str) else rec.get("data")
            if data is not None:
                extract(data, rec.get("ts"), msgs)
    # Одно сообщение приходит несколько раз (история + живой поток) — оставляем по одному
    seen, uniq = set(), []
    for m in msgs:
        key = (m["author"], m["text"], (m["ts"] or "")[:16])
        if key not in seen:
            seen.add(key)
            uniq.append(m)
    uniq.sort(key=lambda m: m["ts"] or "")
    start = datetime.fromisoformat(live_start) if live_start else None
    for m in uniq:  # секунда от начала эфира — чтобы сопоставить с видео и расшифровкой
        if start and m["ts"]:
            m["sec"] = round((datetime.fromisoformat(m["ts"]) - start).total_seconds())
    (webinar_dir / "chat.json").write_text(json.dumps(uniq, ensure_ascii=False, indent=1), encoding="utf-8")
    (webinar_dir / "chat.txt").write_text("\n".join(
        f"[{(m['ts'] or '')[11:19]}] {'★ ' if m['staff'] else ''}{m['author']}: {m['text']}" for m in uniq),
        encoding="utf-8")
    return len(uniq)
