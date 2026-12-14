"""SEO из наших же данных разведки: то, чего нет ни в одном готовом SEO-скилле.

1. Вопросы аудитории — дословные вопросы зрителей из чатов вебинаров 19 школ (наш «Reddit» на русском):
   заголовки, разделы и FAQ статей языком клиента (идея yoyothesheep/claude-skills, только без Ahrefs и Reddit).
2. Карта тем у конкурентов — о чём говорят школы (лендинги, письма, боты, каналы, эфиры) × спрос в поиске × рост
   в Google → вердикт (идея semantic-gap-analysis, inhouseseo). Правило хозяина: тема, о которой никто не говорит,
   нужна, только если спрос растёт или он заметный, — иначе «пропустить».
3. Формула приоритета плана тем: спрос + рост + вопросы аудитории + соответствие продукту − конкуренция
   (идея seo-keyword, rampstackco) → П1/П2/П3 пересчитываются сами.
4. Что заходит в каналах — лучшие посты против худших по просмотрам (относительно своего канала): какие темы и
   приёмы отличают «залетевшие» посты (идея content-ideas-from-social, SE Ranking, без Planable).

Итог — data/seo/<логин>/mine.json; план (plan.json) получает баллы и приоритеты.
"""
import json
import logging
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from .config import INVESTIGATIONS_DIR
from .investigation import copy_of

log = logging.getLogger("scout.seo_mine")

# Темы рынка ИИ-обучения: (название, слова в тексте, запрос для Google Trends; "" — не поисковая тема, а вопрос клиента)
THEMES = [
    ("Вайбкодинг", r"вайб.?код|vibe.?cod|cursor|курсор|lovable|bolt\.new|replit", "вайбкодинг"),
    ("ИИ-агенты", r"(ии|ai|нейро)[ -]?агент|агент[аыов]* (для|на|в) |ии-сотрудник|цифров\w+ сотрудник", "ии агенты"),
    ("Автоматизация (n8n, Make)", r"\bn8n\b|make\.com|автоматизац|zapier", "n8n"),
    ("Промпты / промпт-инженер", r"промп?т|prompt", "промпт инженер"),
    ("ИИ-архитектор", r"архитектор\w* (ии|ai|нейро|решени)|(ии|ai)[ -]архитектор", "ии архитектор"),
    ("Резюме и поиск работы", r"резюме|собеседован|hh\.ru|хедхантер|ваканси", "нейросеть для резюме"),
    ("Профессии и карьера в ИИ", r"професси|карьер|трудоустр|зарплат", "профессии в ии"),
    ("Заработок на нейросетях", r"заработ|доход|монетиз", "заработок на нейросетях"),
    ("Фриланс и заказчики", r"фриланс|заказчик|kwork|биржа", "фриланс нейросети"),
    ("Доступ из России / VPN", r"\bвпн\b|\bvpn\b|в росси|из росси|зарубежн\w+ карт", "chatgpt в россии"),
    ("ChatGPT", r"chat.?gpt|чат.?гпт|\bgpt", "chatgpt"),
    ("Claude", r"claude|клод", "claude"),
    ("Сайты нейросетью", r"сайт|лендинг|тильд", "нейросеть для создания сайта"),
    ("Приложения и боты", r"приложени|телеграм.?бот|чат.?бот", "создать приложение"),
    ("Картинки, фото, видео", r"картинк|изображен|midjourney|миджорни|кандинск|аватар|генерац\w+ (фото|видео)|видео ?генерац", "нейросеть для фото"),
    ("Тексты и контент", r"контент|копирайт|рилс|reels|написать пост|тексты", "нейросеть для текста"),
    ("Маркетинг и продажи", r"маркетинг|маркетолог|лидоген|воронк\w* продаж|таргет", "нейросети в маркетинге"),
    ("ИИ в бизнесе / руководителю", r"бизнес|руководител|собственник|предпринимат|внедрен", "ии для бизнеса"),
    ("Старт с нуля / без кода", r"с нуля|новичк|начинающ|без опыта|не программист|без кода|без программирован", "обучение нейросетям"),
    ("Цена, рассрочка, оплата", r"сколько стоит|\bцена\b|стоимост|рассрочк|скидк|дорого", ""),
    ("Время, запись, формат", r"сколько (времени|часов|длится)|запись будет|будет запись|повтор|доступ к (курсу|материал)|расписан", ""),
    ("«А мне подойдёт?» (возраст, уровень)", r"возраст|\b[4-7]\d лет|пенсион|мне подойд|подойдет ли|получится ли|смогу ли", ""),
    ("Компьютер и телефон", r"телефон|смартфон|ноутбук|компьютер|айфон|андроид|android|macbook|\bмак\b", ""),
    ("Безопасность и данные", r"безопасн|конфиденц|персональн\w+ данн|утечк", ""),
]
_THEMES = [(n, re.compile(rx, re.I), t) for n, rx, t in THEMES]

QWORDS = re.compile(r"^(а |и |но |подскажите,? |скажите,? )?(как|что|где|сколько|можно|зачем|почему|какой|какая|какие|каким|"
                    r"нужно ли|нужен ли|нужна ли|есть ли|подойд|будет ли|когда|кто|реально ли|правда)\b", re.I)
NOISE = re.compile(r"слышн|видно\b|звук|тормоз|не грузит|не открывается|экран|ссылк[уа]? (дай|скин|пришл)|где ссылк|"
                   r"всем привет|добрый вечер|здравствуйте\W*$|^\W*$|кодов\w* слов|слог\b|розыгрыш", re.I)


def _norm(s: str) -> str:
    return " ".join(s.lower().replace("ё", "е").split())


def themes_of(text: str) -> list[str]:
    t = _norm(text)
    return [n for n, rx, _ in _THEMES if rx.search(t)]


def _funnels() -> list[Path]:
    if not INVESTIGATIONS_DIR.exists():
        return []
    return [d for d in sorted(INVESTIGATIONS_DIR.iterdir()) if d.is_dir() and not copy_of(d)]


def _read(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


# ---------- 1. Вопросы аудитории из чатов вебинаров ----------
def questions() -> dict:
    seen, per_theme, repeats = set(), defaultdict(list), Counter()
    total = 0
    for d in _funnels():
        for chat in d.glob("webinar*/chat.json"):
            for m in _read(chat, []) or []:
                text = " ".join((m.get("text") or "").split())
                if m.get("staff") or not (12 <= len(text) <= 260) or NOISE.search(text):
                    continue
                if "?" not in text and not QWORDS.search(text):
                    continue
                key = re.sub(r"[^\wа-я ]", "", _norm(text))
                repeats[key] += 1
                if key in seen:
                    continue
                seen.add(key)
                total += 1
                for th in themes_of(text):
                    per_theme[th].append({"q": text, "school": d.name[18:], "len": len(text)})
    out = []
    for th, items in per_theme.items():
        schools = {x["school"] for x in items}
        # примеры: средней длины, разные по началу, сначала с «?»
        items.sort(key=lambda x: ("?" not in x["q"], abs(x["len"] - 70)))
        ex, starts = [], set()
        for x in items:
            st = " ".join(_norm(x["q"]).split()[:3])
            if st in starts:
                continue
            starts.add(st)
            ex.append(x["q"])
            if len(ex) >= 12:
                break
        out.append({"theme": th, "count": len(items), "schools": len(schools), "examples": ex})
    out.sort(key=lambda x: -x["count"])
    top = [{"q": k, "n": n} for k, n in repeats.most_common(25) if n >= 3]
    return {"total": total, "themes": out, "repeated": top}


# ---------- 2. Карта тем у конкурентов ----------
def _funnel_text(d: Path) -> str:
    parts = []
    for p in [d / "landing" / "text.txt", *sorted(d.glob("email/*/body.txt"))[:60], *sorted(d.glob("webinar*/transcript.txt"))]:
        try:
            parts.append(p.read_text(encoding="utf-8", errors="replace")[:150_000])
        except Exception:
            pass
    for p in [d / "telegram" / "messages.jsonl", *d.glob("magnets/*tg-*/posts.jsonl")]:
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    parts.append(json.loads(line).get("text") or "")
        except Exception:
            pass
    return _norm("\n".join(parts))


def texts() -> dict[str, str]:
    """Тексты всех воронок (без пустых разведок) — читаем один раз на весь разбор."""
    out = {}
    for d in _funnels():
        t = _funnel_text(d)
        if len(t) >= 500:
            out[d.name] = t
    return out


def gap_map(queries: dict, trends: dict, asked: dict, funnel_texts: dict) -> dict:
    talk = defaultdict(list)  # тема → [сколько раз упомянула школа]
    counted = len(funnel_texts)
    for text in funnel_texts.values():
        for n, rx, _ in _THEMES:
            k = len(rx.findall(text))
            if k >= 3:
                talk[n].append(k)
    demand = {n: round(sum(f["score"] for q, f in queries.items() if not f.get("gone") and rx.search(q)), 1)
              for n, rx, _ in _THEMES}
    hi = sorted(v for v in demand.values() if v)[len([v for v in demand.values() if v]) * 2 // 3] if any(demand.values()) else 0
    rows = []
    for n, rx, tterm in _THEMES:
        schools = len(talk[n])
        share = schools / counted if counted else 0
        tr = trends.get(tterm) if tterm else None
        growth = tr.get("growth") if tr and not tr.get("low") else None
        rising = bool(growth and growth >= 1.3) or bool(tr and tr.get("new"))
        big = demand[n] >= hi and demand[n] > 0
        a = asked.get(n, 0)
        if not tterm:
            verdict = "вопрос клиента — в FAQ каждой статьи"
        elif share >= 0.4:
            verdict = "обязательно — говорят почти все" if (big or rising) else "все говорят, спрос слабый"
        elif schools <= 2:
            verdict = "🔥 занять: спрос есть, конкурентов почти нет" if (rising or big) else "пропустить: никто не говорит и не растёт"
        else:
            verdict = "можно выделиться" if (rising or big or a >= 30) else "нейтрально"
        rows.append({"theme": n, "schools": schools, "of": counted, "depth": statistics.median(talk[n]) if talk[n] else 0,
                     "demand": demand[n], "growth": growth, "rising": rising, "asked": a, "verdict": verdict, "trend": tterm})
    order = {"🔥": 0, "обязательно": 1, "можно": 2, "нейтр": 3, "все говорят": 4, "вопрос": 5, "пропустить": 6}
    rows.sort(key=lambda r: (next((v for k, v in order.items() if r["verdict"].startswith(k)), 9), -r["demand"]))
    return {"funnels": counted, "rows": rows}


# ---------- 3. Формула приоритета плана ----------
def _q5(values: list[float], v: float) -> int:
    """Место значения среди остальных → 1..5 (квинтили)."""
    vs = sorted(values)
    if not vs or vs[-1] == vs[0]:
        return 3
    return 1 + min(4, sum(1 for x in vs if x < v) * 5 // len(vs))


def _trend_pts(tr: dict | None) -> int:
    if not tr or tr.get("low") or tr.get("error"):
        return 3
    if tr.get("new"):
        return 5
    g = tr.get("growth") or 1
    return 5 if g >= 2 else 4 if g >= 1.3 else 3 if g >= 0.77 else 2 if g >= 0.5 else 1


def score_plan(plan: dict, queries: dict, trends: dict, qs: dict, funnel_texts: dict) -> dict:
    topics = plan.get("topics", [])
    if not topics:
        return plan
    all_q = [x for t in qs.get("themes", []) for x in t["examples"]]
    raw = []
    for t in topics:
        rx = re.compile(t.get("match") or re.escape(t["title"].lower()), re.I)
        dem = sum(f["score"] for q, f in queries.items() if not f.get("gone") and rx.search(q))
        asked = [q for q in all_q if rx.search(_norm(q))]
        # конкуренция — доля воронок, которые говорят о теме карточки (3+ упоминания её слов)
        comp = sum(1 for tx in funnel_texts.values() if len(rx.findall(tx)) >= 3) / max(1, len(funnel_texts))
        t["competitors"] = round(comp * len(funnel_texts))
        raw.append((t, dem, asked, comp))
    dems, asks, comps = [x[1] for x in raw], [len(x[2]) for x in raw], [x[3] for x in raw]
    for t, dem, asked, comp in raw:
        pts = {"спрос": _q5(dems, dem), "рост": _trend_pts(trends.get(t.get("trend"))),
               "вопросы": _q5(asks, len(asked)), "продукт": int(t.get("fit", 3)), "конкуренция": _q5(comps, comp)}
        t["points"] = pts
        t["score"] = pts["спрос"] + pts["рост"] + pts["вопросы"] + pts["продукт"] - pts["конкуренция"]
        t["asked"] = asked[:6]
    ranked = sorted(topics, key=lambda t: -t["score"])
    for i, t in enumerate(ranked):
        if not t.get("pinned"):
            t["priority"] = 1 if i < 5 else 2 if i < 10 else 3
    plan["formula"] = "спрос + рост + вопросы аудитории + соответствие продукту − конкуренция (каждое 1–5)"
    plan["scored_at"] = datetime.now().isoformat(timespec="minutes")
    return plan


# ---------- 4. Что заходит в каналах ----------
FEATURES = [
    ("начинается с вопроса", lambda p: "?" in (p["text"].strip().split("\n")[0] if p["text"].strip() else "")),
    ("с картинкой/видео", lambda p: bool(p.get("media") or p.get("note"))),
    ("короткий (< 400 знаков)", lambda p: 0 < len(p["text"]) < 400),
    ("длинный (> 1200 знаков)", lambda p: len(p["text"]) > 1200),
    ("со списком", lambda p: len(re.findall(r"^\s*([-•✅▪️🔹👉]|\d+[.)])", p["text"], re.M)) >= 3),
    ("со ссылкой/кнопкой", lambda p: bool(p.get("links"))),
    ("с цифрами/деньгами", lambda p: bool(re.search(r"\d[\d\s]*(₽|руб|\$|%|тыс|млн)", p["text"]))),
    ("история от первого лица", lambda p: bool(re.search(r"\b(я|мне|мой|моя|меня)\b", _norm(p["text"])[:300]))),
]


def channels() -> dict:
    posts = []
    for meta_p in INVESTIGATIONS_DIR.glob("*/magnets/*tg-*/meta.json"):
        if copy_of(meta_p.parents[2]):
            continue
        meta = _read(meta_p, {}) or {}
        stats = (_read(meta_p.parent / "stats.json", {}) or {}).get("posts", {})
        ch = []
        try:
            lines = (meta_p.parent / "posts.jsonl").read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            if not line.strip():
                continue
            p = json.loads(line)
            v = (stats.get(str(p["id"])) or {}).get("views") or p.get("views") or 0
            if v and (p.get("text") or "").strip():
                p["views"] = v
                p["reactions"] = (stats.get(str(p["id"])) or {}).get("reactions", p.get("reactions", 0))
                p["channel"] = meta.get("title", "")
                ch.append(p)
        if len(ch) >= 8:  # у канала с парой постов «лучшие/худшие» не посчитать
            med = statistics.median(x["views"] for x in ch) or 1
            for x in ch:
                x["rel"] = round(x["views"] / med, 2)
            posts += ch
    if len(posts) < 40:
        return {"ready": False, "posts": len(posts)}
    posts.sort(key=lambda x: -x["rel"])
    k = max(10, len(posts) // 5)
    top, bottom = posts[:k], posts[-k:]

    def share(group, fn):
        return sum(1 for p in group if fn(p)) / len(group)

    def lift(fn):
        a, b = share(top, fn), share(bottom, fn)
        return {"top": round(a * 100), "bottom": round(b * 100), "lift": round((a + 0.02) / (b + 0.02), 2)}

    theme_rows = [{"name": n, **lift(lambda p, rx=rx: bool(rx.search(_norm(p["text"]))))} for n, rx, _ in _THEMES]
    theme_rows = [r for r in theme_rows if r["top"] + r["bottom"] >= 8]
    feat_rows = [{"name": n, **lift(fn)} for n, fn in FEATURES]
    return {"ready": True, "posts": len(posts), "channels": len({p["channel"] for p in posts}),
            "themes": sorted(theme_rows, key=lambda r: -r["lift"]), "features": sorted(feat_rows, key=lambda r: -r["lift"]),
            "best": [{"channel": p["channel"], "rel": p["rel"], "views": p["views"], "ts": p["ts"],
                      "text": " ".join(p["text"].split())[:220]} for p in top[:12]]}


# ---------- Что изменилось за неделю ----------
def snapshot(d: Path, queries: dict, trends: dict, qs: dict, gaps: dict, plan: dict | None):
    """Снимок состояния после разбора → history.jsonl (по одному на день: последний за день заменяет прежний)."""
    from . import seo
    snap = {"at": datetime.now().isoformat(timespec="minutes"),
            "queries": sorted(q for q, f in queries.items() if not f.get("gone")),
            "groups": {g["group"]: g["score"] for g in seo.groups(queries, trends)},
            "trends": {k: v.get("growth") for k, v in trends.items() if v.get("growth") and not v.get("low")},
            "talk": {r["theme"]: r["schools"] for r in gaps.get("rows", [])},
            "verdict": {r["theme"]: r["verdict"] for r in gaps.get("rows", [])},
            "asked": {t["theme"]: t["count"] for t in qs.get("themes", [])},
            "topics": {t["id"]: {"title": t["title"], "priority": t.get("priority"), "score": t.get("score"),
                                 "status": t.get("status")} for t in (plan or {}).get("topics", [])}}
    hp = d / "history.jsonl"
    lines = [l for l in (hp.read_text(encoding="utf-8").splitlines() if hp.exists() else []) if l.strip()]
    lines = [l for l in lines if json.loads(l)["at"][:10] != snap["at"][:10]][-60:]
    lines.append(json.dumps(snap, ensure_ascii=False))
    hp.write_text("\n".join(lines) + "\n", encoding="utf-8")


def changes(d: Path) -> dict:
    """Сравнение последнего снимка со снимком ~неделю назад (самый свежий из тех, что старше 6 дней)."""
    hp = d / "history.jsonl"
    hist = [json.loads(l) for l in (hp.read_text(encoding="utf-8").splitlines() if hp.exists() else []) if l.strip()]
    if not hist:
        return {"ready": False, "items": []}
    now = hist[-1]
    cut = datetime.fromisoformat(now["at"]).timestamp() - 6 * 86400
    olds = [h for h in hist[:-1] if datetime.fromisoformat(h["at"]).timestamp() <= cut]
    if not olds:
        return {"ready": False, "since": hist[0]["at"], "items": []}
    old = olds[-1]
    items = []
    pr = {1: "🟢 П1", 2: "🟡 П2", 3: "🔴 П3"}
    for tid, t in now["topics"].items():
        o = old["topics"].get(tid)
        if not o:
            items.append(("plan", f"Новая тема в плане: «{t['title']}» — {pr.get(t['priority'], '')}"))
        elif o.get("priority") != t.get("priority"):
            up = (t.get("priority") or 9) < (o.get("priority") or 9)
            items.append(("plan", f"{'⬆️' if up else '⬇️'} «{t['title']}»: {pr.get(o['priority'], '?')} → {pr.get(t['priority'], '?')}"))
        if o and o.get("status") != t.get("status"):
            items.append(("status", f"«{t['title']}»: {o.get('status') or 'идея'} → {t.get('status')}"))
    newq = sorted(set(now["queries"]) - set(old["queries"]))
    goneq = sorted(set(old["queries"]) - set(now["queries"]))
    if newq:
        items.append(("search", f"Новых формулировок в подсказках: {len(newq)} (например: {', '.join(newq[:5])})"))
    if goneq:
        items.append(("search", f"Пропало из подсказок: {len(goneq)} (например: {', '.join(goneq[:3])})"))
    for g, v in now["groups"].items():
        ov = old["groups"].get(g)
        if ov and abs(v - ov) / ov >= 0.15:
            items.append(("search", f"Спрос «{g}»: {ov} → {v} ({'+' if v > ov else ''}{round((v - ov) / ov * 100)}%)"))
    for th, n in now["talk"].items():
        on = old["talk"].get(th, 0)
        if n - on >= 2:
            items.append(("rivals", f"О теме «{th}» заговорили ещё {n - on} школ (было {on}, стало {n})"))
    for th, v in now["verdict"].items():
        ov = old["verdict"].get(th)
        if ov and ov != v and (v.startswith("🔥") or ov.startswith("🔥")):
            items.append(("rivals", f"«{th}»: {ov} → {v}"))
    for th, n in now["asked"].items():
        on = old["asked"].get(th, 0)
        if n - on >= 15:
            items.append(("asked", f"Вопросов про «{th}» на эфирах: +{n - on} (всего {n})"))
    return {"ready": True, "since": old["at"], "now": now["at"], "items": [{"kind": k, "text": t} for k, t in items]}


# ---------- Три направления запуска: кто ищет, хотят ли учиться, растёт ли, кто уже там ----------
# хозяин: «спрос по направлениям» был по темам, с которых я начинал сбор (сам положил «заработок», «резюме» в
# «карьеру») — подмена. Теперь направление = кто ищет, по словам в самом запросе (seo.AUDIENCES), и у каждого — всё,
# что нужно для решения о запуске.
# (второй заход): «карьера» и «заработать» — тоже новички, только с другим мотивом («без вложений и обмана новичку»).
# Поэтому сначала уровень — профи (задача/инструмент/бизнес) или нет, а у остальных — мотив. Направление — по словам запроса.
PRO_RX = re.compile(r"\bapi\b|интеграц|автоматизац|агент|n8n|cursor|claude code|python|\bкод|таблиц|excel|эксель|1с|\bcrm|битрикс|"
                    r"amocrm|аналитик|анализ данн|презентац|отчет|бизнес|компани|внедрени|руковод|отдел|под ключ|маркетолог|"
                    r"маркетинг|продаж|rag\b", re.I)
DIRECTIONS = [
    # (название, слова мотива; None — все профи, запросы Google Trends, темы карты конкурентов)
    ("Новички: разобраться и пользоваться",
     r"как пользоваться|что это|что такое|бесплатн|без регистрации|на русском|в россии|на телефоне|скачать|для фото|для видео|"
     r"картинк|для текста|для начинающих|с нуля|chatgpt|нейросет\w* для",
     ["chatgpt", "chatgpt как пользоваться", "нейросеть бесплатно", "обучение нейросетям", "нейросети для начинающих"],
     ["Старт с нуля / без кода", "ChatGPT", "Доступ из России / VPN"]),
    ("Новички: заработать", r"заработ|зарабат|доход|без вложений|фриланс|монетиз",
     ["заработок на нейросетях", "фриланс нейросети"], ["Заработок на нейросетях", "Фриланс и заказчики"]),
    ("Новички: работа и новая профессия", r"резюме|ваканси|професси|зарплат|трудоустр|как стать|инженер|работа с|карьер|собеседован",
     ["профессии в ии", "нейросеть для резюме", "промпт инженер", "работа с нейросетями"],
     ["Профессии и карьера в ИИ", "Резюме и поиск работы", "Промпты / промпт-инженер"]),
    ("Новички: сделать своё (вайбкодинг, сайт, бот)", r"вайб|vibe|сайт|приложени|\bбот|создать",
     ["вайбкодинг", "создать приложение", "нейросеть для создания сайта"], ["Вайбкодинг", "Сайты нейросетью", "Приложения и боты"]),
    ("Профи: задачи, инструменты, бизнес", None,
     ["ии агенты", "ии для бизнеса", "n8n", "claude", "нейросети в маркетинге"],
     ["ИИ в бизнесе / руководителю", "ИИ-агенты", "Автоматизация (n8n, Make)", "Маркетинг и продажи", "Claude"]),
]
LEARN = re.compile(r"курс|обучени|научиться|учиться|уроки|школ[аы]|тренинг|где учат|как стать|с нуля", re.I)
FREE = re.compile(r"бесплатн|без вложений|скачать|без регистрации|даром", re.I)
SERVICE = re.compile(r"под ключ|купить|заказать|услуг|разработк|внедрени|интегратор|агентств", re.I)


def _in_direction(q: str, motive) -> bool:
    if motive is None:
        return bool(PRO_RX.search(q))
    return not PRO_RX.search(q) and bool(re.search(motive, q, re.I))


def directions(queries: dict, trends: dict, gaps: dict, qs: dict) -> dict:
    live = {q: f for q, f in queries.items() if not f.get("gone")}
    total = sum(f["score"] for f in live.values()) or 1
    member = {q: {n for n, mot, _, _ in DIRECTIONS if _in_direction(q, mot)} for q in live}
    rows_by_theme = {r["theme"]: r for r in gaps.get("rows", [])}
    asked_by_theme = {t["theme"]: t for t in qs.get("themes", [])}
    out = []
    for name, motive, tterms, themes in DIRECTIONS:
        mine = {q: f for q, f in live.items() if name in member[q]}
        dem = sum(f["score"] for f in mine.values()) or 0
        part = lambda rx: round(sum(f["score"] for q, f in mine.items() if rx.search(q)) / dem * 100) if dem else 0
        # пересечение с другими направлениями: «нейросеть для таблиц бесплатно» — и новичок, и практик
        only = sum(f["score"] for q, f in mine.items() if member[q] == {name})
        gr = [(t, trends[t]["growth"]) for t in tterms if t in trends and trends[t].get("growth") and not trends[t].get("low")]
        gvals = sorted(g for _, g in gr)
        comp = [rows_by_theme[t]["schools"] / max(1, rows_by_theme[t]["of"]) for t in themes if t in rows_by_theme]
        asked = sum(asked_by_theme[t]["count"] for t in themes if t in asked_by_theme)
        ask_ex = [x for t in themes if t in asked_by_theme for x in asked_by_theme[t]["examples"][:3]][:8]
        top = sorted(mine.items(), key=lambda x: -x[1]["score"])
        learn_top = [q for q, f in top if LEARN.search(q)][:10]
        out.append({
            "name": name, "queries": len(mine), "demand": round(dem, 1), "share": round(dem / total * 100),
            "only_share": round(only / dem * 100) if dem else 0,
            "learn": part(LEARN), "free": part(FREE), "service": part(SERVICE),
            "growth": gvals[len(gvals) // 2] if len(gvals) >= 2 else None, "growth_terms": gr,
            "competition": round(sum(comp) / len(comp) * 100) if comp else None, "asked": asked, "asked_examples": ask_ex,
            "top": [q for q, _ in top[:12]], "learn_top": learn_top,
            # спрос тех, кто хочет учиться и не ищет «бесплатно», — ближе всего к покупателю курса
            "buyers": round(sum(f["score"] for q, f in mine.items() if LEARN.search(q) and not FREE.search(q)) / total * 100, 1),
        })
    return {"total_queries": len(live), "rows": out}


def run(login: str) -> dict:
    """Пересчитать всё и обновить баллы плана. Вызывается после сбора подсказок/трендов и по кнопке."""
    from . import seo
    d = seo._dir(login)
    queries = seo._read(d / "queries.json", {})
    trends = (seo._read(d / "trends.json", {}) or {}).get("terms", {})
    qs = questions()
    asked = {t["theme"]: t["count"] for t in qs["themes"]}
    ft = texts()
    gaps = gap_map(queries, trends, asked, ft)
    ch = channels()
    mine = {"at": datetime.now().isoformat(timespec="minutes"), "questions": qs, "gaps": gaps, "channels": ch,
            "directions": directions(queries, trends, gaps, qs)}
    seo._write(d / "mine.json", mine)
    plan = seo._read(d / "plan.json", None)
    if plan:
        plan = score_plan(plan, queries, trends, qs, ft)
        seo._write(d / "plan.json", plan)
    snapshot(d, queries, trends, qs, gaps, plan)
    log.info("SEO-разбор %s: вопросов %d, тем %d, постов %s", login, qs["total"], len(gaps["rows"]), ch.get("posts"))
    return mine
