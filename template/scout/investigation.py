"""Расследование — одна папка на одну воронку.

Все модули пишут события в общую хронологию events.jsonl:
из неё потом собирается отчёт «Путь клиента».
"""
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .config import INVESTIGATIONS_DIR


DEFAULT_OWNER = os.getenv("SCOUT_DEFAULT_OWNER", "admin")  # чьи разведки без owner в meta.json (созданы до пространств)


def _meta(d: Path) -> dict:
    try:
        return json.loads((d / "meta.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def owner_of(d: Path) -> str:
    """Логин участника, которому принадлежит разведка: каждый видит только свои."""
    return _meta(d).get("owner") or DEFAULT_OWNER


def copy_of(d: Path) -> str:
    """Папка-ссылка: участник получил чужую готовую разведку (та же воронка — агент её второй раз не проходит).
    В папке только meta.json с copy_of — содержимое и всё новое по воронке берётся из оригинала."""
    return _meta(d).get("copy_of", "")


def shared_with(login: str) -> set[str]:
    """Чужие разведки, добавленные участнику ссылкой."""
    if not INVESTIGATIONS_DIR.exists():
        return set()
    return {m["copy_of"] for d in INVESTIGATIONS_DIR.iterdir() if d.is_dir()
            and (m := _meta(d)).get("copy_of") and (m.get("owner") or DEFAULT_OWNER) == login}


def link_copy(original: str, created_by: str, owner: str) -> "Investigation":
    """Добавить участнику чужую разведку этой воронки ссылкой — без новой заявки конкуренту."""
    src = _meta(INVESTIGATIONS_DIR / original)
    inv = Investigation.create(src.get("source_url", ""), created_by, owner)
    meta = _meta(inv.path)
    inv.write_json("meta.json", {**meta, "copy_of": original})
    return inv


TRACKING_PARAMS = re.compile(r"^(utm_\w+|fbclid|gclid|yclid|_openstat|ysclid|roistat\w*|from|ref|igsh|si)$", re.I)


def normalize_url(url: str) -> str:
    """Ссылка без меток и мелких отличий — чтобы узнать ту же самую страницу в библиотеке.
    https://www.site.ru/page/?utm_source=x#top → site.ru/page"""
    from urllib.parse import parse_qsl, urlencode
    u = urlparse(url.strip())
    host = (u.hostname or "").lower().removeprefix("www.")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(u.query) if not TRACKING_PARAMS.match(k)))
    path = u.path.rstrip("/") or ""
    return f"{host}{path}" + (f"?{query}" if query else "")


def find_previous(url: str) -> list[dict]:
    """Разведки этой же ссылки, от новых к старым."""
    key, found = normalize_url(url), []
    if not INVESTIGATIONS_DIR.exists():
        return found
    for d in sorted(INVESTIGATIONS_DIR.iterdir(), reverse=True):
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if meta.get("copy_of"):
            continue  # папка-ссылка — сама разведка лежит в оригинале
        if normalize_url(meta.get("source_url", "")) == key:
            title = ""
            links = d / "landing" / "links.json"
            if links.exists():
                title = json.loads(links.read_text(encoding="utf-8")).get("title", "")
            found.append({"name": d.name, "created": meta.get("created_at", ""), "title": title,
                          "by": meta.get("created_by", "")})
    return found


def _slug(url: str) -> str:
    host = urlparse(url).netloc or "link"
    return re.sub(r"[^a-zA-Z0-9.-]+", "-", host).strip("-")[:50]


class Investigation:
    def __init__(self, path: Path):
        self.path = path
        self.path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def create(cls, source_url: str, created_by: str = "", owner: str = "") -> "Investigation":
        name = f"{datetime.now():%Y-%m-%d_%H%M%S}_{_slug(source_url)}"
        inv = cls(INVESTIGATIONS_DIR / name)
        inv.write_json("meta.json", {
            "source_url": source_url,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "created_by": created_by,  # кто из команды запустил
            "owner": owner or DEFAULT_OWNER,  # логин: чьё пространство (разведки других участников не видно)
        })
        return inv

    def dir(self, name: str) -> Path:
        d = self.path / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_json(self, rel: str, data) -> Path:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def log_event(self, channel: str, kind: str, summary: str, files: list[str] | None = None, **extra):
        """Добавить касание в хронологию (channel: landing/telegram/email/webinar/instagram)."""
        event = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "channel": channel,
            "kind": kind,
            "summary": summary,
            "files": files or [],
            **extra,
        }
        with open(self.path / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
