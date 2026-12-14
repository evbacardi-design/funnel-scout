"""SEO: семантическое ядро по поисковым подсказкам Яндекса и Google — без Вордстата и без аккаунтов.

Подсказки — то, что выпадает, пока человек печатает запрос: поисковик показывает самые частые продолжения. Поэтому
место в подсказках и то, на скольких «хвостах» (буквы, вопросы, второй уровень) запрос всплывает, — оценка
популярности. Точных «N человек в месяц» тут нет: их даёт только Вордстат (хозяин не в РФ, заявка — мучение).

Данные участника — data/seo/<логин>/:
  seeds.json    стартовые темы [{text, group}] — группы = направления, которые сравниваем («руководитель», «карьера»…)
  queries.json  {запрос: {score, y, g, hits, seed, group, depth, first, last}}
  runs.json     история сборов [{at, total, new: [...]}] — новые формулировки = «взлетающие»
  plan.json     план тем П1/П2/П3 + ответы на вопросы («какой запуск»), статусы карточек меняются в панели
"""
import json
import os
import logging
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger("scout.seo")

SEO_DIR = DATA_DIR / "seo"
LETTERS = "абвгдежзиклмнопрстуфхцчшэюя"
QUESTIONS = ("как", "что", "зачем", "где", "сколько", "можно ли", "лучшая", "бесплатно")
STATUSES = ("идея", "в работе", "написано", "на сайте")
DEPTH2 = 12  # самые популярные формулировки темы раскрываем ещё на уровень вглубь — там длинные хвосты
PAUSE = 0.35  # между запросами к подсказкам: вежливо, без блокировок

DEFAULT_SEEDS = [
    ("нейросети для руководителя", "Руководитель / маркетолог / ИИ-архитектор"),
    ("ии для бизнеса", "Руководитель / маркетолог / ИИ-архитектор"),
    ("нейросети для маркетолога", "Руководитель / маркетолог / ИИ-архитектор"),
    ("нейросети в маркетинге", "Руководитель / маркетолог / ИИ-архитектор"),
    ("ии архитектор", "Руководитель / маркетолог / ИИ-архитектор"),
    ("внедрение ии в компании", "Руководитель / маркетолог / ИИ-архитектор"),
    ("ии агенты для бизнеса", "Руководитель / маркетолог / ИИ-архитектор"),
    ("профессия в ии", "ИИ для карьеры"),
    ("нейросеть для резюме", "ИИ для карьеры"),
    ("работа с нейросетями", "ИИ для карьеры"),
    ("как зарабатывать на нейросетях", "ИИ для карьеры"),
    ("промпт инженер", "ИИ для карьеры"),
    ("курсы по нейросетям", "ИИ для карьеры"),
    ("нейросети для начинающих", "Для стартующих"),
    ("как пользоваться нейросетью", "Для стартующих"),
    ("нейросеть бесплатно", "Для стартующих"),
    ("chatgpt как пользоваться", "Для стартующих"),
    ("обучение нейросетям с нуля", "Для стартующих"),
    ("вайбкодинг", "Вайбкодинг и свои приложения"),
    ("создать приложение с помощью нейросети", "Вайбкодинг и свои приложения"),
    ("нейросеть для создания сайта", "Вайбкодинг и свои приложения"),
    ("нейросеть для таблиц", "Практики: задачи и инструменты"),
    ("нейросеть для excel", "Практики: задачи и инструменты"),
    ("нейросеть для презентаций", "Практики: задачи и инструменты"),
    ("нейросеть для анализа данных", "Практики: задачи и инструменты"),
    ("нейросеть для написания кода", "Практики: задачи и инструменты"),
    ("claude code", "Практики: задачи и инструменты"),
    ("cursor ai", "Практики: задачи и инструменты"),
    ("n8n нейросеть", "Практики: задачи и инструменты"),
    ("ии агент на n8n", "Практики: задачи и инструменты"),
    ("api chatgpt", "Практики: задачи и инструменты"),
    ("промпты для маркетолога", "Практики: задачи и инструменты"),
    ("нейросеть для отдела продаж", "Практики: задачи и инструменты"),
    ("автоматизация бизнеса с помощью ии", "Практики: задачи и инструменты"),
    ("нейросеть для 1с", "Практики: задачи и инструменты"),
    ("rag нейросеть", "Практики: задачи и инструменты"),
]

_running: set[str] = set()

# Слова «про ИИ»: тема про нейросети — и запрос должен быть про них. Иначе перебор по буквам тащит мусор
# («профессия в ии» + «и» → «профессия иисуса христа», «профессия вики прутковской» — сбор)
AI_WORDS = re.compile(r"(^|\W)(ии|ai|аи)(\W|$)|нейро|нейрон|искусствен|chat\s?gpt|чат\s?гпт|gpt|гпт|промпт|промт|prompt|"
                      r"вайб|vibe|claude|клод|gemini|midjourney|миджорни|кандинск|шедеврум|алис|deepseek|дипсик|llm|агент|"
                      r"машинн\w+ обучен|генерац|сгенерир", re.I)


def relevant(q: str, seed: str) -> bool:
    return not AI_WORDS.search(seed) or bool(AI_WORDS.search(q))


def _dir(login: str) -> Path:
    d = SEO_DIR / (login or os.getenv("SCOUT_DEFAULT_OWNER", "admin"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(p: Path, data):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def seeds(login: str) -> list[dict]:
    s = _read(_dir(login) / "seeds.json", None)
    return s if s else [{"text": t, "group": g} for t, g in DEFAULT_SEEDS]


def save_seeds(login: str, text: str) -> list[dict]:
    """Из поля панели: строки «Группа: запрос» (или просто «запрос» — группа «Общее»)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        group, _, q = line.rpartition(":")
        q = " ".join(q.lower().split())
        if q and q not in [x["text"] for x in out]:
            out.append({"text": q, "group": group.strip() or "Общее"})
    _write(_dir(login) / "seeds.json", out)
    return out


def _get(url: str) -> list[str]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                                             "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            return [s for s in data[1] if isinstance(s, str)][:10]
        except Exception as e:
            log.debug("Подсказки %s: %s", url[:80], e)
            time.sleep(2 + attempt * 3)
    return []


def suggest(prefix: str) -> dict[str, list[str]]:
    """Подсказки Яндекса и Google на начало запроса."""
    q = urllib.parse.quote(prefix)
    y = _get(f"https://suggest.yandex.ru/suggest-ff.cgi?part={q}&uil=ru&v=4")
    time.sleep(PAUSE + random.random() * 0.2)
    g = _get(f"https://suggestqueries.google.com/complete/search?client=firefox&hl=ru&gl=ru&q={q}")
    time.sleep(PAUSE + random.random() * 0.2)
    return {"y": y, "g": g}


def _norm(s: str) -> str:
    return " ".join(s.lower().replace("ё", "е").split())


def _add(found: dict, res: dict[str, list[str]], weight: float, seed: dict, depth: int):
    for src, w_src in (("y", 1.0), ("g", 0.7)):  # Яндекс важнее: пишем для русскоязычной аудитории
        for rank, s in enumerate(res[src], 1):
            q = _norm(s)
            if len(q) < 4 or not relevant(q, seed["text"]):
                continue
            f = found.setdefault(q, {"score": 0.0, "y": None, "g": None, "hits": 0, "seed": seed["text"],
                                     "group": seed["group"], "depth": depth})
            f["score"] += w_src * weight * (11 - rank) / 10
            f["hits"] += 1
            f[src] = rank if f[src] is None else min(f[src], rank)
            f["depth"] = min(f["depth"], depth)


def collect_seed(seed: dict) -> dict:
    """Все формулировки вокруг одной темы: сама тема, тема + буква, вопрос + тема, затем вглубь самых популярных."""
    found: dict = {}
    base = seed["text"]
    _add(found, suggest(base), 2.0, seed, 0)
    _add(found, suggest(base + " "), 2.0, seed, 0)
    for ch in LETTERS:
        _add(found, suggest(f"{base} {ch}"), 1.0, seed, 1)
    for qw in QUESTIONS:
        pre = f"{qw} {base}" if qw not in ("лучшая", "бесплатно") else f"{base} {qw}"
        _add(found, suggest(pre), 1.2, seed, 1)
    top = [q for q, _ in sorted(found.items(), key=lambda x: -x[1]["score"]) if q != _norm(base)][:DEPTH2]
    for q in top:
        _add(found, suggest(q + " "), 0.6, seed, 2)
    return found


def collect(login: str) -> dict:
    """Полный сбор по темам участника (10–30 минут). Блокирующая — запускать в потоке."""
    if login in _running:
        return {"error": "сбор уже идёт"}
    _running.add(login)
    d = _dir(login)
    try:
        old = _read(d / "queries.json", {})
        now = datetime.now().isoformat(timespec="minutes")
        merged: dict = {}
        sd = seeds(login)
        for i, seed in enumerate(sd, 1):
            _write(d / "progress.json", {"at": now, "done": i - 1, "total": len(sd), "seed": seed["text"]})
            for q, f in collect_seed(seed).items():
                m = merged.get(q)
                if not m or f["score"] > m["score"]:  # запрос всплыл у нескольких тем — оставляем тему, где он сильнее
                    merged[q] = f
        new = [q for q in merged if q not in old]
        for q, f in merged.items():
            f["score"] = round(f["score"], 2)
            f["first"] = (old.get(q) or {}).get("first", now)
            f["last"] = now
        for q, f in old.items():  # пропавшие из подсказок оставляем, но помечаем (спрос ушёл)
            if q not in merged:
                merged[q] = {**f, "gone": True}
        _write(d / "queries.json", merged)
        runs = _read(d / "runs.json", [])
        runs.append({"at": now, "total": len([f for f in merged.values() if not f.get("gone")]),
                     "new": sorted(new, key=lambda q: -merged[q]["score"])[:200] if old else []})
        _write(d / "runs.json", runs[-30:])
        log.info("SEO %s: собрано %d запросов, новых %d", login, len(merged), len(new))
        try:
            collect_trends(login)
        except Exception:
            log.exception("SEO: Google Trends не собрался")
        try:
            from .seo_mine import run as mine
            mine(login)  # вопросы аудитории, карта тем, формула плана, что заходит в каналах
        except Exception:
            log.exception("SEO: разбор не удался")
        return {"total": len(merged), "new": len(new)}
    finally:
        (d / "progress.json").unlink(missing_ok=True)
        _running.discard(login)


# ---------- Google Trends: растёт тема или падает (за год, Россия) ----------
# С сервера Google Trends быстро отвечает 429 «слишком много запросов» (: треть тем по одной не собралась).
# Поэтому по 5 тем в одном запросе: все линии в нём делятся на одно число, рост каждой темы (её последние 3 месяца
# к первым трём) от этого не меняется. Маленькая тема рядом с большой сжимается до нулей — её спрашиваем отдельно.
TREND_PAUSE = 20


def _series(terms: list[str]):
    try:
        from pytrends.request import TrendReq
    except ImportError:
        return None
    for attempt in range(3):
        try:
            t = TrendReq(hl="ru-RU", tz=-180)
            t.build_payload(terms, geo="RU", timeframe="today 12-m")
            return t.interest_over_time()
        except Exception as e:
            log.info("Trends %s: %s", terms, str(e)[:120])
            time.sleep(90 * (attempt + 1))
    return None


def _trend_of(values: list) -> dict:
    series = [int(v) for v in values]
    nonzero = sum(1 for v in series if v)
    head, tail = series[:13], series[-13:]
    h, tl = sum(head) / max(1, len(head)), sum(tail) / max(1, len(tail))
    return {"series": series, "low": nonzero < 12,  # почти пусто — в Google этот запрос ищут редко
            "growth": round(tl / h, 2) if h else None, "new": not h and tl > 0}


def trend(term: str) -> dict | None:
    df = _series([term])
    if df is None:
        return None
    if df.empty or term not in df:
        return {"series": [], "growth": None, "low": True}
    return _trend_of(df[term].tolist())


def trend_terms(login: str) -> list[str]:
    plan = _read(_dir(login) / "plan.json", {}) or {}
    from .seo_mine import THEMES
    terms = ([x["text"] for x in seeds(login)] + [t["trend"] for t in plan.get("topics", []) if t.get("trend")]
             + [t for _, _, t in THEMES if t])
    return list(dict.fromkeys(terms))


def collect_trends(login: str) -> dict:
    d = _dir(login)
    old = _read(d / "trends.json", {}).get("terms", {})
    out: dict = {}
    terms = trend_terms(login)

    def progress(done, what):
        _write(d / "progress.json", {"at": datetime.now().isoformat(timespec="minutes"), "done": done,
                                     "total": len(terms), "seed": f"Google Trends: {what}"})

    for i in range(0, len(terms), 5):
        batch = terms[i:i + 5]
        progress(i, ", ".join(batch))
        df = _series(batch)
        for term in batch:
            if df is not None and not df.empty and term in df:
                r = _trend_of(df[term].tolist())
                if not r["low"]:
                    out[term] = r
        time.sleep(TREND_PAUSE)
    for k, term in enumerate([t for t in terms if t not in out]):  # маленькие (или не ответил Google) — по одной
        progress(len(terms) - 1, term)
        r = trend(term)
        if r is not None:
            out[term] = r
        elif old.get(term) and not old[term].get("error"):
            out[term] = {**old[term], "stale": True}  # Google не ответил — оставляем прошлое значение
        else:
            out[term] = {"series": [], "growth": None, "low": True, "error": True}
        time.sleep(TREND_PAUSE)
    _write(d / "trends.json", {"at": datetime.now().isoformat(timespec="minutes"), "terms": out})
    return out


_mining: set[str] = set()


def start_mine(login: str) -> bool:
    """Пересчитать разбор (вопросы, карта тем, каналы, баллы плана) без нового сбора подсказок — ~1 мин."""
    if login in _mining:
        return False

    def go():
        _mining.add(login)
        try:
            from .seo_mine import run
            run(login)
        except Exception:
            log.exception("SEO: разбор не удался")
        finally:
            _mining.discard(login)
    threading.Thread(target=go, daemon=True).start()
    return True


def start(login: str) -> bool:
    if login in _running:
        return False
    threading.Thread(target=collect, args=(login,), daemon=True).start()
    return True


# ---------- Кто ищет: по словам в самом запросе, а не по теме, с которой начинали сбор ----------
# хозяин: «ИИ для карьеры» набралось из «как зарабатывать… без вложений», «резюме», «курсы бесплатно» — это новички
# и ищущие работу, а не профи. Профи ищет задачу и инструмент («нейросеть для таблиц», «claude code», «агент на n8n»).
AUDIENCES = [
    ("Новичок: знакомится с ИИ",
     r"бесплатн|с нуля|для начинающих|новичк|что это|что такое|как пользоваться|как начать|с чего начать|без регистрации|"
     r"без вложений|простыми словами|для чайников|на телефоне|скачать|на русском|в россии|как работает|кто это|\bэто$|"
     r"это что|зачем нужн|"),
    ("Хочет учиться (может купить курс)", r"курс|обучени|научиться|учиться|уроки|школ[аы]|тренинг|где учат|сертификат"),
    ("Ищет работу или заработок", r"резюме|ваканси|работ[аеуы]\b|професси|зарплат|заработ|зарабат|доход|фриланс|удаленн|трудоустр|без опыта|"
                                  r"собеседован|карьер"),
    ("Практик: решает задачу инструментом",
     r"\bapi\b|интеграц|автоматизац|агент|n8n|make\b|cursor|курсор|claude code|python|\bкод|rag\b|таблиц|excel|эксель|1с|"
     r"\bcrm|битрикс|amocrm|аналитик|анализ|презентац|отчет|настро|промпт для|промпты для|подключ|маркетплейс|wildberries|ozon|"
     r"для создания|для генерации|для написания|для обработки|для редактирования|для перевода|\bбот|чат.?бот|телеграм.?бот"),
    ("Бизнес и руководители", r"бизнес|компани|внедрени|руковод|отдел|сотрудник|под ключ|предпринимат|b2b|для команды|собственник"),
]
_AUD = [(n, re.compile(rx.rstrip("|"), re.I)) for n, rx in AUDIENCES]


def audience(q: str) -> list[str]:
    return [n for n, rx in _AUD if rx.search(q)] or ["Не понять по запросу"]


def audiences(qs: dict) -> list[dict]:
    """Таблица «кто ищет»: запрос с несколькими признаками считается в каждой группе."""
    out: dict = {}
    live = {q: f for q, f in qs.items() if not f.get("gone")}
    total = sum(f["score"] for f in live.values()) or 1
    for q, f in live.items():
        for a in audience(q):
            g = out.setdefault(a, {"audience": a, "queries": 0, "score": 0.0, "top": []})
            g["queries"] += 1
            g["score"] += f["score"]
            g["top"].append((f["score"], q))
    for g in out.values():
        g["share"] = round(g["score"] / total * 100)
        g["score"] = round(g["score"], 1)
        g["top"] = [q for _, q in sorted(g["top"], reverse=True)[:10]]
    order = [n for n, _ in AUDIENCES] + ["Не понять по запросу"]
    return sorted(out.values(), key=lambda g: order.index(g["audience"]))


def groups(qs: dict, tr: dict | None = None) -> list[dict]:
    """Сравнение направлений: сколько живых формулировок и суммарная популярность — ответ на «какой запуск»."""
    out: dict = {}
    for q, f in qs.items():
        if f.get("gone"):
            continue
        g = out.setdefault(f["group"], {"group": f["group"], "queries": 0, "score": 0.0, "top": [], "seeds": set()})
        g["queries"] += 1
        g["seeds"].add(f["seed"])
        g["score"] += f["score"]
        g["top"].append((f["score"], q))
    for g in out.values():
        g["score"] = round(g["score"], 1)
        g["per_seed"] = round(g["score"] / max(1, len(g["seeds"])), 1)  # тем в направлениях разное число — сравниваем и среднее
        gr = sorted(x["growth"] for t in g["seeds"] if (x := (tr or {}).get(t)) and x.get("growth") and not x.get("low"))
        # медиана роста фраз направления; по одной фразе вывод о направлении не делаем (: «×12» по одной фразе)
        g["growth"] = gr[len(gr) // 2] if len(gr) >= 2 else None
        g["growth_n"] = len(gr)
        g["seeds"] = len(g["seeds"])
        g["top"] = [q for _, q in sorted(g["top"], reverse=True)[:8]]
    return sorted(out.values(), key=lambda g: -g["score"])


def seo_changes(d: Path) -> dict:
    from .seo_mine import changes
    return changes(d)


def overview(login: str) -> dict:
    d = _dir(login)
    qs = _read(d / "queries.json", {})
    runs = _read(d / "runs.json", [])
    live = sorted(((q, f) for q, f in qs.items() if not f.get("gone")), key=lambda x: -x[1]["score"])
    tr = _read(d / "trends.json", {})
    return {
        "running": login in _running,
        "progress": _read(d / "progress.json", None),
        "seeds": seeds(login),
        "last_run": runs[-1]["at"] if runs else None,
        "total": len(live),
        "groups": groups(qs, tr.get("terms")),
        "trends": tr,
        "rising": [{"q": q, **qs[q]} for q in (runs[-1]["new"] if runs else [])[:40] if q in qs],
        "queries": [{"q": q, **f, "aud": audience(q)} for q, f in live[:1500]],
        "audiences": audiences(qs),
        "plan": _read(d / "plan.json", None),
        "mine": _read(d / "mine.json", None),
        "changes": seo_changes(d),
        "mining": login in _mining,
        "statuses": STATUSES,
        **_ai_part(login),
    }



def _ai_part(login: str) -> dict:
    from . import llm, seo_ai
    try:
        return {"ai": seo_ai.load(login), "ai_ids": seo_ai.reports(login)[:20], "ai_running": seo_ai.is_running(login),
                "has_key": bool(llm.api_key()), "provider": llm.provider()}
    except Exception:
        log.exception("SEO: ИИ-разбор не прочитался")
        return {"ai": None, "ai_ids": [], "ai_running": False, "has_key": False, "provider": ""}


def set_status(login: str, topic_id: str, status: str) -> bool:
    p = _dir(login) / "plan.json"
    plan = _read(p, None)
    if not plan or status not in STATUSES:
        return False
    for t in plan.get("topics", []):
        if t.get("id") == topic_id:
            t["status"] = status
            t["status_at"] = datetime.now().isoformat(timespec="minutes")
            _write(p, plan)
            return True
    return False


async def weekly_loop():
    """Каждый понедельник с 06:00 — новый сбор подсказок у всех, у кого есть SEO (новые формулировки = взлетающие)."""
    import asyncio
    done_week = None
    while True:
        await asyncio.sleep(1800)
        now = datetime.now()
        week = now.strftime("%G-%V")
        if now.weekday() != 0 or now.hour < 6 or done_week == week:
            continue
        done_week = week
        for d in SEO_DIR.iterdir() if SEO_DIR.exists() else []:
            if d.is_dir() and (d / "queries.json").exists():
                await asyncio.to_thread(collect, d.name)
                from . import seo_ai  # после сбора — ИИ-разбор свежих данных (если есть ключ)
                await asyncio.to_thread(seo_ai.run, d.name, "понедельник")
