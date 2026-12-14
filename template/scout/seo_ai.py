"""ИИ-разбор SEO (хозяин): Claude читает всё, что собрала вкладка «SEO» (подсказки, кто ищет, рост, вопросы из чатов
вебинаров, карта тем, каналы, план) и пишет выводы: что брать, о чём делать контент, что изменилось.

Ключ общий с «Анализом» (llm.py: Anthropic sk-ant- или OpenRouter sk-or-). Отчёты — data/seo/<логин>/ai/<время>.json.
Сам — после понедельничного сбора подсказок, если есть ключ; вручную — кнопка «🤖 ИИ-разбор» во вкладке.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime

from . import llm

log = logging.getLogger("scout.seo_ai")
BUDGET = 260_000  # символов данных в запросе (~0,5–1 $ за разбор)
_running: set[str] = set()

SYSTEM = """Ты — сильный SEO-стратег и маркетолог онлайн-образования в России. Работаешь на владельца онлайн-школы
(его продукты и темы — в плане plan.json и в карточках с полем fit).
Пишешь по-русски, простыми словами, без воды и без англицизмов там, где есть русское слово. Владелец — не технарь.
Опираешься ТОЛЬКО на данные из запроса; где данных мало — прямо говоришь. Где есть цифра Вордстата (показов в месяц) — опирайся на неё; где нет — популярность это место и частота
в подсказках Яндекса/Google. Не выдумывай цифры."""

TASK = """Вот данные вкладки «SEO» (JSON, сжатый). Поля: directions — спрос по направлениям (уровень × мотив), audiences — кто ищет,
groups — темы сбора, rising — новые формулировки с прошлого сбора, top_queries — самые популярные запросы [запрос, балл подсказок, кто ищет, показов в месяц по Вордстату или null], wordstat_gaps — большой спрос, а у сайта ни визитов, ни позиций, site_weak — сайт ниже 10-го места, site_top — что уже приводит людей,
trends — рост в Google Trends (growth: во сколько раз последние 3 месяца выше прошлого года), questions — вопросы зрителей
в чатах вебинаров конкурентов, gaps — карта тем (спрос × сколько конкурентов об этом говорят), channels — что заходит в Telegram-каналах
конкурентов, plan — текущий план тем П1–П3 со статусами, changes — что изменилось за неделю.

<data>
{data}
</data>

{previous}

Напиши разбор в Markdown строго по разделам:

## Главное за 30 секунд
3–5 пунктов: что делать на этой неделе.

## Что ищут и что растёт
Кто ищет (новички / учиться / заработок / практики / бизнес) и какие формулировки взлетают. Отдельно — сигналы роста по Trends.

## Свободные ниши
Темы, где спрос есть, а конкуренты молчат. Правило владельца: тему, о которой никто не говорит, брать, ТОЛЬКО если она растёт
или её много ищут; иначе — «пропустить» с объяснением.

## План: П1 / П2 / П3
Согласен ли ты с текущим планом? Что поднять, что опустить, что добавить — с причиной по данным.

## 15 тем для контента
Таблица: тема (заголовок для статьи / рилса / поста) | ключевая фраза | формат | для кого | почему сейчас.

## Вопросы аудитории, на которые надо ответить
10 самых частых или болезненных вопросов из чатов — и как ответить в контенте или на эфире.

## Что изменилось с прошлого разбора
{changes_hint}

## Ограничения
Чего не хватает в данных и насколько можно доверять выводам."""


def _pack(login: str) -> str:
    from .seo import overview
    o = overview(login)
    mine = o.get("mine") or {}
    data = {
        "last_run": o.get("last_run"), "total_queries": o.get("total"),
        "directions": mine.get("directions"),
        "audiences": [{k: a[k] for k in ("audience", "queries", "share", "top")} for a in o.get("audiences", [])],
        "groups": [{k: g[k] for k in ("group", "queries", "score", "growth", "top")} for g in o.get("groups", [])],
        "rising": [r["q"] for r in o.get("rising", [])],
        "trends": {t: {"growth": v.get("growth"), "new": v.get("new")} for t, v in ((o.get("trends") or {}).get("terms") or {}).items()
                   if not v.get("low")},
        "questions": mine.get("questions"), "gaps": mine.get("gaps"), "channels": mine.get("channels"),
        "plan": o.get("plan"), "changes": o.get("changes"),
        # платформа «Око»: точный спрос Вордстата, «спрос есть, а нас нет», где сайт ниже 10-го места
        "wordstat_gaps": (o.get("oko") or {}).get("gaps"), "site_weak": (o.get("oko") or {}).get("weak"),
        "site_top": ((o.get("oko") or {}).get("ours") or [])[:30],
        "wordstat_growing": (o.get("oko") or {}).get("growing"), "team_watch": (o.get("oko") or {}).get("watch"),
        "site_totals": (o.get("oko") or {}).get("site_totals"),
    }
    ws = (o.get("oko") or {}).get("wordstat") or {}
    head = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    top, room = [], BUDGET - len(head)
    for q in o.get("queries", []):
        item = json.dumps([q["q"], round(q["score"], 1), q.get("aud", []), (ws.get(q["q"].lower()) or {}).get("n")], ensure_ascii=False)
        if room - len(item) < 0:
            break
        top.append(item)
        room -= len(item) + 1
    return head[:-1] + ',"top_queries":[' + ",".join(top) + "]}"


def _dir(login: str):
    from .seo import _dir as seo_dir
    d = seo_dir(login) / "ai"
    d.mkdir(parents=True, exist_ok=True)
    return d


def reports(login: str) -> list[str]:
    d = _dir(login)
    return sorted((p.stem for p in d.glob("*.json")), reverse=True)


def load(login: str, rid: str | None = None) -> dict | None:
    ids = reports(login)
    rid = rid or (ids[0] if ids else None)
    if not rid:
        return None
    try:
        return {"id": rid, **json.loads((_dir(login) / f"{rid}.json").read_text(encoding="utf-8"))}
    except Exception:
        return None


def is_running(login: str) -> bool:
    return login in _running


def run(login: str, source: str = "кнопка") -> dict | None:
    """Блокирующая (вызывать из потока). Без ключа ничего не пишет."""
    if login in _running or not llm.api_key():
        return None
    _running.add(login)
    try:
        prev = next((r.get("report") for r in (load(login, i) for i in reports(login)) if r and r.get("report")), "")
        previous = (f"Прошлый разбор (для сравнения):\n<previous>\n{prev[:6000]}\n</previous>" if prev else "")
        hint = "Сравни с прошлым разбором." if prev else "Это первый разбор — сравнивать пока не с чем, так и напиши."
        r = llm.ask(SYSTEM, TASK.format(data=_pack(login), previous=previous, changes_hint=hint), 24000)
        out = {"created": datetime.now().isoformat(timespec="minutes"), "source": source}
        out.update({"report": r.pop("text"), **r} if not r.get("error") else r)
        (_dir(login) / f"{datetime.now():%Y-%m-%d_%H%M}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("SEO ИИ-разбор для %s: %s", login, out.get("error") or f"{out.get('cost_usd', 0)} $ ({out.get('provider')})")
        return out
    except Exception:
        log.exception("SEO ИИ-разбор упал")
        return None
    finally:
        _running.discard(login)


def start(login: str) -> bool:
    if login in _running:
        return False
    if not llm.api_key():
        return False
    threading.Thread(target=run, args=(login,), daemon=True).start()
    return True
