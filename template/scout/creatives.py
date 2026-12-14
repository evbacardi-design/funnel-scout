"""Креативы: рекламные баннеры и объявления на крупных сайтах (vc.ru, Дзен, Mail.ru…) — рекламная сеть Яндекса и VK.

Как ловим (проба с сервера в Нидерландах показала: российская реклама показывается — РСЯ на Дзене, Adfox на vc.ru,
VK-реклама на Mail.ru):
1. «Прогрев»: агент в настоящем Chrome (не headless — рекламные сети отсеивают ботов) заходит на сайты разведанных
   ИИ-школ и на статьи про нейросети → попадает в их ретаргетинг и в интерес «ИИ / обучение».
2. Обход сайтов с рекламой: листает страницу, находит рекламные блоки (метка «Реклама», ссылки рекламных сетей,
   рекламные фреймы), снимает каждый картинкой, сохраняет текст и домен рекламодателя (он написан в самом объявлении).
3. НА РЕКЛАМУ НЕ НАЖИМАЕМ: клик по чужому объявлению списывает деньги рекламодателя. Домен берём из текста.
Профиль браузера постоянный (data/creatives/profile) — так копятся куки ретаргетинга между заходами.
Итог — data/creatives/index.json, картинки data/creatives/img/ (и копия на Google Диск, папка Scout/Креативы).
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .config import DATA_DIR, INVESTIGATIONS_DIR

log = logging.getLogger("scout.creatives")

DIR = DATA_DIR / "creatives"
IMG = DIR / "img"
INDEX = DIR / "index.json"
PROFILE = DIR / "profile"
EVERY_HOURS = 0.5  # пауза между обходами: мониторим почти постоянно (хозяин)
MEM_MIN_MB = 1500  # меньше свободной памяти — обход ждёт (эфиры важнее)

# Хозяин: «главное — настройся на инфобиз и нейросети». Общие сайты — только те, где реклама шла под интересы
# (Дзен, vc.ru, Mail.ru, hi-tech); новостные ленты (РБК, Лента, КП) давали магазины и банки — убраны
SITES = [
    "https://dzen.ru/news/rubric/computers", "https://dzen.ru/news/rubric/business", "https://dzen.ru",
    "https://vc.ru/ai", "https://vc.ru/marketing", "https://vc.ru",
    "https://hi-tech.mail.ru", "https://mail.ru",
]
# Хозяин: нужна реклама ВСЕГО рынка ИИ-обучения, а не только разведанных школ. Поэтому:
# 1) прогрев крупными школами и курсами по ИИ (ретаргетинг всего рынка);
# 2) поиск про нейросети (интерес для рекламных сетей + реклама в самой выдаче по запросу);
# 3) свежие статьи про ИИ — там реклама подбирается под тему страницы (контекст).
BIG_SCHOOLS = [
    "https://zerocoder.ru", "https://university.zerocoder.ru", "https://skillbox.ru", "https://netology.ru", "https://gb.ru",
    "https://practicum.yandex.ru", "https://eduson.academy", "https://skypro.ru", "https://otus.ru", "https://productstar.ru",
    "https://contented.ru", "https://skillfactory.ru", "https://geekschool.ru", "https://neural-university.ru",
    "https://synergy.ru", "https://getcourse.ru", "https://skillspace.ru", "https://eduson.academy/ai",
]
QUERIES = [
    # нейросети
    "курсы нейросетей", "вайбкодинг обучение", "как заработать на нейросетях", "ии агенты для бизнеса",
    "обучение chatgpt с нуля", "курс промпт инженер", "нейросети для бизнеса обучение", "создать сайт с помощью нейросети",
    "бесплатный вебинар нейросети", "нейросети для маркетолога курс", "профессия с нейросетями", "claude обучение",
    # инфобиз
    "онлайн курсы с трудоустройством", "бесплатный вебинар заработок", "как запустить онлайн школу", "новая профессия онлайн обучение",
    "курсы удаленной работы", "интенсив по заработку в интернете", "марафон по нейросетям", "наставничество онлайн бизнес",
    # агенты (хозяин: «конкретно гуглить как сделать агента, нейро агент»)
    "как сделать ии агента", "нейро агент", "нейроагент для бизнеса", "как создать агента в chatgpt", "ии агент своими руками",
    "ии агенты обучение", "как сделать чат бота с нейросетью", "n8n агенты обучение", "агент на нейросети для продаж", "автоматизация бизнеса ии агенты",
]
QUERIES_PER_RUN = 6
SEO_KEYS = re.compile(r"агент|нейросет|нейро|вайб|chatgpt|gpt|промпт|курс|обучени|заработ", re.I)


def _queries() -> list[str]:
    """Свои запросы + самые популярные ключи из вкладки «SEO» (подсказки Яндекса и Google по темам хозяина) — те же слова,
    которые ищут люди, и под них школы покупают рекламу."""
    out = list(QUERIES)
    try:
        from .investigation import DEFAULT_OWNER
        from .seo import _dir
        qs = json.loads((_dir(DEFAULT_OWNER) / "queries.json").read_text(encoding="utf-8"))
        top = sorted((q for q in qs if SEO_KEYS.search(q)), key=lambda q: -float(qs[q].get("score", 0)))[:60]
        out += top
    except Exception:
        pass
    return list(dict.fromkeys(out))
SEARCH = [  # поисковики с рекламой в выдаче; Яндекс с сервера может спросить капчу — тогда пропускаем, не отвечаем
    "https://ya.ru/search/?text={q}", "https://go.mail.ru/search?q={q}", "https://dzen.ru/search?query={q}",
]  # Google не нужен (хозяин: «гуглить» — просто «искать»; рекламы в Google в РФ нет)
ARTICLE_HUBS = [  # откуда брать свежие статьи про ИИ (ссылки на сами статьи собираем на лету)
    ("https://vc.ru/ai", r"^https://vc\.ru/(ai|marketing|services|tech|future)/\d+"),
    ("https://habr.com/ru/hubs/artificial_intelligence/articles/", r"^https://habr\.com/ru/(articles|companies/[^/]+/articles)/\d+"),
    ("https://dzen.ru/search?query=нейросети", r"^https://dzen\.ru/a/"),
    ("https://pikabu.ru/tag/Нейросети", r"^https://pikabu\.ru/story/"),
    # teletype.in: реклама Яндекса зашита прямо в статьи и в конец (хозяин); статья — teletype.in/@автор/адрес
    ("https://teletype.in/search?q=нейросети", r"^https://teletype\.in/@[^/?#]+/[^/?#]+"),
    ("https://teletype.in/", r"^https://teletype\.in/@[^/?#]+/[^/?#]+"),
    # инфобиз: статьи про онлайн-обучение, заработок, онлайн-школы
    ("https://dzen.ru/search?query=онлайн%20курсы", r"^https://dzen\.ru/a/"),
    ("https://dzen.ru/search?query=заработок%20в%20интернете", r"^https://dzen\.ru/a/"),
    ("https://teletype.in/search?q=онлайн%20школа", r"^https://teletype\.in/@[^/?#]+/[^/?#]+"),
    ("https://vc.ru/education", r"^https://vc\.ru/(education|marketing|ai|life)/\d+"),
    ("https://pikabu.ru/tag/Онлайн-курсы", r"^https://pikabu\.ru/story/"),
]
ARTICLES_PER_HUB = 4
CAPTCHA = re.compile(r"showcaptcha|captcha|google\.com/sorry|unusual traffic|необычный трафик|подтвердите, что запросы отправляли вы|я не робот", re.I)
OWN_SITES = re.compile(r"(^|\.)(vc\.ru|dzen\.ru|mail\.ru|rbc\.ru|lenta\.ru|kp\.ru|pikabu\.ru|yandex\.ru|ya\.ru|vk\.com|ok\.ru|"
                       r"mradx\.net|adfox\.ru|yastatic\.net)$", re.I)
DOMAIN = re.compile(r"(?<![\w.@-])((?:[a-zа-яё0-9-]+\.)+(?:ru|рф|com|online|pro|io|ai|net|org|club|school|academy|me|su|info|tech|app|store|shop|tv))(?![\w-])", re.I)
CTA = re.compile(r"перейти|узнать|подробнее|купить|заказать|записаться|зарегистр|скачать|играть|смотреть|получить|оформить", re.I)
# Слова целиком: «агент» ловил «агентство», «бот» — «работа» и «ботинки» (Kari и Love Republic попадали в «ИИ»,)
AI_TOPIC = re.compile(r"нейросет|нейронк|нейро-|(?<![\w])(ии|ai|аи)(?![\w])|chat ?gpt|(?<![\w])gpt|claude|gemini|midjourney|вайб.?код|"
                      r"(?<![\w])(ии-)?агент(ы|ов|ам|а)?(?![\w])|промпт|искусственн\w* интеллект|no.?code|(?<![\w])(чат-?)?бот(ы|ов|а)?(?![\w])", re.I)
INFOBIZ = re.compile(r"курс|обучени|вебинар|практикум|марафон|интенсив|мастер-?класс|школ|урок|професси|заработ|доход|"
                     r"наставни|эфир|бесплатн\w* (урок|занят)|научит|освоит", re.I)

# Рекламные блоки на странице: метка «Реклама» или ссылки/фреймы рекламных сетей → поднимаемся до карточки разумного размера
FIND_JS = r"""() => {
  const AD = /yabs\.yandex|an\.yandex|adfox|\/goLink|clickURL|r\.mail\.ru\/redir|mradx\.net|ads\.vk|ad\.mail\.ru|erid=/i;
  const seeds = new Set();
  for (const el of document.querySelectorAll('span,div,p,a,small')) {
    const t = (el.childElementCount === 0 ? el.textContent : '').trim();
    // метка «Реклама» — но не ссылка «Реклама» в меню/подвале сайта (страница для рекламодателей: lenta.ru, rbc.ru)
    if (/^Реклама(\s|$|\.|·)/.test(t) && t.length < 40 && !el.closest('a,nav,footer,header')) seeds.add(el);
  }
  for (const a of document.querySelectorAll('a[href]')) if (AD.test(a.href)) seeds.add(a);
  for (const f of document.querySelectorAll('iframe')) if (AD.test(f.src || '') && f.offsetWidth > 150 && f.offsetHeight > 60) seeds.add(f);
  const boxes = [];
  for (const s of seeds) {
    let el = s, best = null;
    for (let i = 0; i < 9 && el && el !== document.body; i++, el = el.parentElement) {
      const r = el.getBoundingClientRect();
      if (r.width >= 220 && r.height >= 80 && r.width <= 1400 && r.height <= 1100) { best = el; if (r.height >= 140 && r.width >= 280) break; }
    }
    if (!best) continue;
    const r = best.getBoundingClientRect();
    if (r.width < 220 || r.height < 80) continue;
    if (r.width > 1250 && r.height > 450) continue;  // целый раздел страницы, а не объявление
    if (best.querySelectorAll('a[href]').length > 8) continue;  // меню, лента статей «Популярное», подвал
    boxes.push(best);
  }
  // убираем вложенные дубли: оставляем внешний контейнер
  const uniq = boxes.filter((b, i) => !boxes.some((o, j) => j !== i && o !== b && o.contains(b)));
  return [...new Set(uniq)].slice(0, 25).map((b, i) => {
    b.setAttribute('data-scout-ad', String(i));
    const r = b.getBoundingClientRect();
    return {i, text: (b.innerText || '').replace(/\s+\n/g, '\n').trim().slice(0, 900),
            links: [...b.querySelectorAll('a[href]')].map(a => a.href).slice(0, 6),
            imgs: [...b.querySelectorAll('img')].map(im => im.src).filter(Boolean).slice(0, 3),
            frame: b.tagName === 'IFRAME' ? b.src : '', w: Math.round(r.width), h: Math.round(r.height),
            adlink: b.tagName === 'IFRAME' || [...b.querySelectorAll('a[href]')].some(a => AD.test(a.href))};
  });
}"""

_lock = asyncio.Lock()


def _read() -> dict:
    try:
        return json.loads(INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {"items": {}, "runs": []}


def _write(d: dict):
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(INDEX)


def _domain(text: str, links: list[str]) -> str:
    for m in DOMAIN.finditer(text.lower()):
        d = m.group(1).removeprefix("www.")
        if not OWN_SITES.search(d):
            return d
    for u in links:  # прямые ссылки (не через рекламный редирект)
        h = (urlparse(u).hostname or "").removeprefix("www.")
        if h and not OWN_SITES.search(h) and "yandex" not in h and "mail.ru" not in h:
            return h
    return ""


def _school_domains() -> set[str]:
    out = set()
    for d in INVESTIGATIONS_DIR.iterdir() if INVESTIGATIONS_DIR.exists() else []:
        try:
            u = json.loads((d / "meta.json").read_text(encoding="utf-8")).get("source_url", "")
            h = (urlparse(u).hostname or "").removeprefix("www.")
            if h and h != "t.me":
                out.add(h)
                out.add(".".join(h.split(".")[-2:]))
        except Exception:
            continue
    return out


def _school_urls(limit: int = 8) -> list[str]:
    urls = []
    for d in sorted(INVESTIGATIONS_DIR.iterdir(), reverse=True) if INVESTIGATIONS_DIR.exists() else []:
        try:
            u = json.loads((d / "meta.json").read_text(encoding="utf-8")).get("source_url", "")
            if u.startswith("http") and "t.me" not in u:
                urls.append(u)
        except Exception:
            continue
    return urls[:limit]


# Категории рекламы для фильтров в панели (хозяин: «Товарка, Инфобиз, ИИ и дальше, если будут появляться»).
# Считаются при каждом показе по тексту и домену — новые правила сразу работают и для старых креативов.
# Порядок важен только для «Другое»: креатив без единой категории.
CATEGORIES = [
    ("ИИ", None, None),  # своё правило: AI_TOPIC
    ("Инфобиз", re.compile(r"курс|обучени|вебинар|практикум|марафон|интенсив|мастер-?класс|онлайн-?школ|урок|професси[яюи] |"
                           r"наставни|научит|освоит|сертификат|диплом|mba", re.I),
     re.compile(r"skillbox|netology|gb\.ru|geekbrains|foxford|eduson|skypro|otus|productstar|zerocoder|practicum|contented|skillfactory|"
                r"synergy|uchi\.ru|getcourse|neural-university|skillspace|hexlet|yandex-?practicum", re.I)),
    ("Товарка", re.compile(r"скидк|распродаж|−\s?\d+\s?%|-\d+\s?%|маркетплейс|доставк|магазин|коллекци|новинк|одежд|обув|"
                           r"ботин|сапог|кроссов|плать|куртк|духи|косметик|смартфон|ноутбук|телевизор|бытов\w* техник|товар", re.I),
     re.compile(r"ozon|wildberries|(^|\.)wb\.ru|dns-shop|goldapple|loverepublic|lamoda|kari|rivegauche|furla|mvideo|eldorado|megamarket|"
                r"aliexpress|market\.yandex|magnit|perekrestok|vkusvill|samokat|lemanapro|letu|sportmaster|detmir|zarina|befree|gloria-?jeans|ostin|citilink|svyaznoy", re.I)),
    ("Финансы", re.compile(r"банк|кредит|вклад|ипотек|кредитн\w* карт|дебетов|кэшбэк|инвест|брокер|страхов|займ|процент\w* годов", re.I),
     re.compile(r"sber|tinkoff|tbank|alfa|vtb|gazprombank|raiffeisen|sovcombank|finance\.|banki\.ru|pochtabank|otpbank|mtsbank", re.I)),
    ("Недвижимость", re.compile(r"квартир|новостро|(^|\W)жк(\W|$)|недвижим|застройщик|апартамент|таунхаус|загородн", re.I),
     re.compile(r"domclick|cian|avito\.ru/nedv|pik\.ru|samolet|etalon|lsr|arctland|dom\.rf", re.I)),
    ("Путешествия", re.compile(r"путешеств|экскурси|тур(ы|ов)?(\W|$)|отел|авиабилет|курорт|отдых", re.I),
     re.compile(r"tripster|ostrovok|tutu|aviasales|onetwotrip|sutochno|travel", re.I)),
    ("Игры", re.compile(r"(?<![\w])игр(а|ы|ай|ать)(?![\w])|завоюй|онлайн-?игр|бета-тест", re.I), re.compile(r"games|playgame|game\.", re.I)),
    ("Здоровье", re.compile(r"здоровь|лекарств|болеет|пневмони|иммунитет|витамин|сыворотк|аптек|врач|клиник|(?<![\w])кож[аеиу]", re.I),
     re.compile(r"cytamins|cycloferon|apteka|eapteka|zdravcity|gemotest|invitro|doctu", re.I)),
    ("Авто", re.compile(r"автомобил|(?<![\w])авто(?![\w])|кроссовер|седан|автосалон|тест-драйв", re.I),
     re.compile(r"auto\.ru|drom|avtoved|haval|chery|geely|lada", re.I)),
    ("Бизнес-сервисы", re.compile(r"crm|для бизнеса|предпринимател|бухгалтер|хостинг|облак|онлайн-?касс|маркетинг\w* для", re.I),
     re.compile(r"bitrix|amocrm|digital\.sber|predprinimatel|reg\.ru|timeweb|selectel|kontur|moedelo|1c\.ru", re.I)),
    ("Соцреклама", re.compile(r"береги|помоги|благотвор|пожертв|донор|министерств|мчс", re.I), re.compile(r"\.gov\.ru|ответственность\.рф|help", re.I)),
]


def categories(v: dict) -> list[str]:
    text = f'{v.get("title", "")} {v.get("text", "")}'
    dom = f'{v.get("domain", "") or ""} {v.get("title", "")}'  # домен бывает только в заголовке (finance.mail.ru)
    # Плитки-анонсы самой площадки без рекламодателя (Mail.ru: «Путешествие по Уралу … Новости») — не реклама, своя категория
    if not v.get("domain") and re.search(r"(Новости|Авто|Здоровье|Леди|Спорт)\s*$", v.get("text", "")):
        return ["Анонсы площадок"]
    out = []
    for name, words, domains in CATEGORIES:
        if name == "ИИ":
            hit = bool(AI_TOPIC.search(text))
        elif name == "Инфобиз" and v.get("school"):
            hit = True
        else:
            hit = bool((domains and dom and domains.search(dom)) or (words and words.search(text)))
        if hit:
            out.append(name)
    return out or ["Другое"]


def tags(text: str) -> list[str]:
    t = []
    if AI_TOPIC.search(text):
        t.append("ИИ")
    if INFOBIZ.search(text):
        t.append("инфобиз")
    return t


async def _scroll(page, steps: int = 6):
    for _ in range(steps):
        await page.mouse.wheel(0, 850)
        await page.wait_for_timeout(1400)


async def _capture(page, site: str, index: dict, schools: set[str]) -> int:
    """Снять рекламные блоки на текущей странице. Возвращает число новых креативов."""
    new = 0
    try:
        found = await page.evaluate(FIND_JS)
    except Exception:
        return 0
    now = datetime.now().isoformat(timespec="minutes")
    # Партнёрская статья целиком под меткой «Реклама» (Дзен: «Практикум, Foxford, Insperia…» — 14 абзацев стали
    # 14 «креативами»): больше трёх блоков без домена и без рекламной ссылки на странице — это текст статьи, не объявления
    weak = [ad for ad in found if not ad["frame"] and not ad.get("adlink") and not _domain(ad["text"], ad["links"])]
    if len(weak) > 3:
        found = [ad for ad in found if ad not in weak]
    for ad in found:
        text = ad["text"]
        if ad["frame"]:  # рекламный фрейм (VK): текст изнутри
            for fr in page.frames:
                if fr.url and ad["frame"][:60] in fr.url:
                    try:
                        text = (await fr.evaluate("document.body ? document.body.innerText : ''"))[:900]
                    except Exception:
                        pass
        dom = _domain(text, ad["links"])
        clean = re.sub(r"\s+", " ", re.sub(r"Реклама[\s·.\d+]*", "", text)).strip()
        if len(clean) < 12 and not dom:
            continue  # пустой блок (место под рекламу без объявления)
        if not (ad.get("adlink") or dom or CTA.search(text)):
            continue  # нет ни рекламной ссылки, ни домена, ни призыва — скорее всего кусок сайта с меткой рядом
        key = hashlib.sha1(f"{dom}|{clean[:160]}".encode()).hexdigest()[:16]
        it = index["items"].get(key)
        if it:
            it["seen"] += 1
            it["last"] = now
            if site not in it["sites"]:
                it["sites"].append(site)
            continue
        IMG.mkdir(parents=True, exist_ok=True)
        img = f"{key}.png"
        try:
            await page.locator(f'[data-scout-ad="{ad["i"]}"]').first.screenshot(path=str(IMG / img), timeout=15000)
        except Exception:
            img = ""
        lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("Реклама")]
        index["items"][key] = {
            "domain": dom, "title": (lines[0] if lines else "")[:160], "text": clean[:700], "img": img,
            "sites": [site], "first": now, "last": now, "seen": 1, "tags": tags(text),
            "school": bool(dom) and (dom in schools or ".".join(dom.split(".")[-2:]) in schools),
            "size": f'{ad["w"]}×{ad["h"]}'}
        new += 1
    return new


async def run_once() -> dict:
    """Один обход: прогрев → сайты → сохранить. ~10–15 минут."""
    if _lock.locked():
        return {"error": "обход уже идёт"}
    async with _lock:
        from playwright.async_api import async_playwright
        from .zoom import _Screen
        index = _read()
        schools = _school_domains()
        stat = {"at": datetime.now().isoformat(timespec="minutes"), "new": 0, "sites": 0, "errors": 0}
        DIR.mkdir(parents=True, exist_ok=True)
        async with _Screen("creatives") as scr:
            env = {**os.environ, "DISPLAY": f":{scr.display}"}
            async with async_playwright() as p:
                ctx = await p.chromium.launch_persistent_context(
                    str(PROFILE), channel="chrome", headless=False, env=env, locale="ru-RU", timezone_id="Europe/Moscow",
                    viewport={"width": 1366, "height": 900}, args=["--window-size=1366,900", "--disable-blink-features=AutomationControlled"])
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                import random
                from urllib.parse import quote

                async def goto(u: str, timeout: int = 60000):
                    """Каждый адрес — в НОВОЙ вкладке. в одной вкладке сайты прогрева оставляли свои JS-переходы,
                    и все поиски и статьи падали «interrupted by another navigation» — обход видел только 12 страниц."""
                    nonlocal page
                    old, page = page, await ctx.new_page()
                    try:
                        await old.close()
                    except Exception:
                        pass
                    await page.goto(u, wait_until="domcontentloaded", timeout=timeout)

                async def visit(u: str, label: str, steps: int = 3) -> bool:
                    """Открыть страницу, пролистать, снять рекламу. На капче — уходим, не отвечаем."""
                    try:
                        await goto(u)
                        await page.wait_for_timeout(3500)
                        if CAPTCHA.search(page.url) or CAPTCHA.search((await page.title()) or ""):
                            log.info("Креативы: %s просит капчу — пропускаю", label)
                            return False
                        for _ in range(steps):
                            await _scroll(page, 3)
                            stat["new"] += await _capture(page, label, index, schools)
                        stat["sites"] += 1
                        return True
                    except Exception as e:
                        stat["errors"] += 1
                        log.info("Креативы: %s — %s", label[:80], str(e).splitlines()[0][:200])
                        return False
                    finally:
                        _write(index)

                try:
                    # 1. Прогрев: разведанные школы + крупные школы по ИИ (ретаргетинг всего рынка)
                    for u in _school_urls(20) + random.sample(BIG_SCHOOLS, 12):
                        try:
                            await goto(u, 45000)
                            await page.wait_for_timeout(4000)
                            await _scroll(page, 2)
                        except Exception:
                            continue
                    # 2. Поиск про нейросети: интерес для рекламных сетей + реклама в выдаче по запросу
                    qs = _queries()
                    for q in random.sample(qs, min(QUERIES_PER_RUN, len(qs))):
                        for tpl in SEARCH[1:] if random.random() < 0.8 else SEARCH:  # ya.ru с сервера почти всегда капча
                            await visit(tpl.format(q=quote(q)), f"поиск «{q}» · {urlparse(tpl).hostname}", steps=1)
                    # 3. Свежие статьи про ИИ — реклама под тему страницы
                    for hub, rx in ARTICLE_HUBS:
                        try:
                            await goto(hub)
                            await page.wait_for_timeout(3500)
                            await _scroll(page, 2)
                            links = await page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.href)")
                        except Exception as e:
                            log.info("Креативы: статьи %s — %s", hub, str(e).splitlines()[0][:200])
                            continue
                        arts = list(dict.fromkeys(u.split("?")[0] for u in links if re.match(rx, u)))[:ARTICLES_PER_HUB]
                        for a in arts:
                            await visit(a, a, steps=3)
                    # 4. Общие сайты с рекламой
                    for site in SITES:
                        try:
                            await goto(site)
                            await page.wait_for_timeout(4000)
                            for _ in range(3):  # реклама подгружается по мере прокрутки — снимаем несколько раз
                                await _scroll(page, 3)
                                stat["new"] += await _capture(page, site, index, schools)
                            stat["sites"] += 1
                        except Exception as e:
                            stat["errors"] += 1
                            log.info("Креативы: %s — %s", site, str(e)[:120])
                        _write(index)
                finally:
                    await ctx.close()
        _trim_profile()
        index["runs"] = (index.get("runs", []) + [stat])[-60:]
        _write(index)
        log.info("Креативы: обход — новых %d, сайтов %d", stat["new"], stat["sites"])
        await _to_drive()
        return stat


def _trim_profile():
    """Кэш браузера после обхода — в корзину (за 2 прохода профиль вырос до 1 ГБ). Куки и история остаются:
    по ним рекламные сети и узнают «интерес к ИИ-школам»."""
    import shutil
    for sub in ("Cache", "Code Cache", "GPUCache", "Service Worker/CacheStorage", "Service Worker/ScriptCache"):
        shutil.rmtree(PROFILE / "Default" / sub, ignore_errors=True)


async def _to_drive():
    """Картинки — на Google Диск (Scout/Креативы), как записи эфиров. На сервере остаются для панели."""
    try:
        from .storage import REMOTE, _rclone, enabled
        if enabled() and IMG.exists():
            await _rclone("copy", "--ignore-existing", str(IMG), f"{REMOTE}/Креативы", timeout=1800)
    except Exception:
        log.exception("Креативы: выгрузка на Диск не удалась")


def overview(only: str = "") -> dict:
    d = _read()
    items = [{"id": k, **v, "cats": categories(v)} for k, v in d["items"].items()]
    if only == "theme":
        items = [i for i in items if i["tags"] or i.get("school")]
    items.sort(key=lambda i: (i["last"], i["seen"]), reverse=True)
    week = datetime.now().timestamp() - 7 * 86400
    return {"running": _lock.locked(), "runs": d.get("runs", [])[-5:], "total": len(d["items"]),
            "theme_total": sum(1 for v in d["items"].values() if v["tags"] or v.get("school")),
            "new_week": sum(1 for v in d["items"].values() if datetime.fromisoformat(v["first"]).timestamp() > week),
            "cat_names": [c[0] for c in CATEGORIES] + ["Другое", "Анонсы площадок"], "items": items[:3000]}


def _live_rooms() -> int:
    """Сколько комнат эфиров пишется прямо сейчас (state.json обновлялся за 10 минут)."""
    from .webinar import ACTIVE
    n = 0
    for st_p in INVESTIGATIONS_DIR.glob("*/webinar*/state.json"):
        try:
            if time.time() - st_p.stat().st_mtime < 600 and json.loads(st_p.read_text(encoding="utf-8")).get("status") in ACTIVE:
                n += 1
        except Exception:
            continue
    return n


def _mem_free_mb() -> int:
    try:
        for line in open("/proc/meminfo", encoding="utf-8"):
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 99999


async def loop():
    """Мониторинг почти без перерыва (хозяин: «лучше мониторить всегда»): обход ≈ 40 мин, пауза EVERY_HOURS.
    Эфиры важнее: Chrome обхода берёт ~0,7 ГБ, поэтому ждём, если свободно < MEM_MIN_MB или пишутся 3+ комнаты."""
    await asyncio.sleep(900)
    while True:
        if _live_rooms() >= 3 or _mem_free_mb() < MEM_MIN_MB:
            log.info("Креативы: сервер занят эфирами (свободно %d МБ) — обход позже", _mem_free_mb())
            await asyncio.sleep(600)
            continue
        try:
            await run_once()
        except Exception:
            log.exception("Креативы: обход упал")
        await asyncio.sleep(EVERY_HOURS * 3600)
