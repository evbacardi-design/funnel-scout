"""Офферы: страницы оплаты/заказа школы и подключённые у неё банки и платёжные сервисы.

Решается в .env (SCOUT_OFFERS, по умолчанию 1): неоплаченный заказ на агента — нормально, агент только НИКОГДА не платит. Поэтому ссылки оплаты
(`magnets.is_payment`) агент теперь открывает и сохраняет страницу: цены, тарифы, рассрочку, дедлайны, способы оплаты.
На странице ничего не нажимаем и ничего не вводим — только смотрим (переход по ссылке GetCourse сам создаёт заказ).

Банки ищем на страницах оплаты (текст, картинки, ссылки, адреса запросов платёжных виджетов) и на лендинге
(видимый текст и картинки, без скриптов: в общих скриптах конструкторов перечислены все платёжки подряд).
Итог по разведке — banks.json (кэш, пересчитывается, когда меняются исходные файлы).
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from .config import HEADLESS
from .investigation import Investigation, normalize_url

log = logging.getLogger("scout.offers")

MAX_TRIES = 25  # всего попыток (с мёртвыми) — у школа-Z в offers.json 87 старых ссылок
MAX_OFFERS = 10  # страниц оплаты на разведку: у школа-Z в рассылке 66 ссылок оплаты, почти все — одни и те же тарифы
_lock = asyncio.Semaphore(1)  # браузер на оффер — по одному, сервер и так занят эфирами

# (название, вид, в тексте/картинках, в адресах запросов и ссылок)
# хозяин: на странице оплаты Арины Алекс видно ~20 способов, а мы нашли 4 — логотипы были картинками без текста.
# Теперь ищем и по разметке страницы: alt/src картинок (/img/payments/vanta_oldpage.png), атрибут GetCourse payment-system="…"
BANKS = [
    ("Т-Банк (Тинькофф)", "банк", r"(?<![а-яёa-z])т-?банк|тинькофф|tinkoff(?!credit)|\bt-?bank\b|t-?pay", r"tinkoff\.ru|tbank\.ru"),
    ("Т-Банк рассрочка / кредит", "рассрочка", r"т-?банк\s*кредит|tinkoff-?credit|t-credit|рассрочк\w*\s+(от\s+)?т-?банк", r"forma\.tinkoff|tinkoffcredit"),
    ("Долями (Т-Банк)", "рассрочка", r"\bдолями\b|dolyame", r"dolyame\.ru"),
    ("Сбербанк / СберPay", "банк", r"сбербанк|сбер\s?pay|sberpay|new_sber_logo|sber_digital|payment-system=\"sberbank\"|\bсбер\b", r"sberbank\.ru|sber\.ru|sberpay"),
    ("Покупай со Сбером (рассрочка)", "рассрочка", r"покупай\s+со\s+сбером|sber_pokupay|pokupay", r"pokupay"),
    ("Альфа-Банк / Alfa Pay", "банк", r"альфа-?\s?(банк|pay|пэй)|alfa-?\s?(bank|pay)|alpha-?_?\s?(bank|pay)|alpha_pay", r"alfabank\.ru|alfa-pay"),
    ("ВТБ", "банк", r"\bвтб\b|\bvtb\b|payment-system=\"vtb\"", r"vtb\.ru"),
    ("WB Кошелёк / WB Pay", "платёжный сервис", r"wb[-_ ]?(pay|кошел)|wb_logo|new_wb_logo|вайлдберриз\s+кошел", r"wb\.ru/pay|wbpay"),
    ("Ozon Банк / Ozon Pay", "банк", r"ozon[-_ ]?(pay|bank|банк)|озон\s*(банк|pay)", r"ozon\.ru/pay|finance\.ozon"),
    ("МТС Pay", "платёжный сервис", r"mts[-_ ]?pay|мтс\s*pay|мтс\s*пэй", r"pay\.mts"),
    ("Mir Pay", "платёжный сервис", r"mir[-_ ]?pay|мир\s*pay", r""),
    ("ВсегдаДа", "рассрочка", r"всег\s?да\s?да|vsegdada", r"vsegdada"),
    ("Ванта", "рассрочка", r"\bванта\b|vanta", r"vanta"),
    ("ПОС Кредит", "рассрочка", r"пос\s*кредит|poscredit|pos-credit", r"poscredit"),
    ("Ресурс развития (рассрочка РБ/КЗ)", "рассрочка", r"ресурс\s+развития|resource_razvitie", r"resource-razvitie|resursrazvitiya"),
    ("АктивКредит (подбор рассрочки)", "рассрочка", r"актив\s?-?кредит|aktiv-?kredit", r"aktivkredit|activkredit"),
    ("Цифровой рубль", "СБП", r"цифров\w+\s+рубл|digital[-_ ]?rub", r""),
    ("GetCourse Payments", "платёжный сервис", r"систем\w*\s+геткурс|gcpay|getcourse\s*payments|payment-system=\"gcpay|jetpay", r"getcourse\.ru/pay|gcpay"),
    ("PayAnyWay", "платёжный сервис", r"payanyway", r"payanyway"),
    # TerPay: подключается к GetCourse скриптом tpgc.terpay.ru — в тексте страницы его нет, только в адресах скриптов/стилей
    ("TerPay", "платёжный сервис", r"terpay|ter-pay|терпей|терпэй", r"terpay\.ru"),
    ("Kaspi (Казахстан)", "банк", r"\bkaspi\b|каспи", r"kaspi\.kz"),
    ("ОТП Банк", "банк", r"\bотп\s*-?\s*банк|\botp\s*bank", r"otpbank\.ru"),
    ("Хоум Банк", "банк", r"хоум\s*(кредит|банк)|home\s*credit", r"homecredit\.ru|homebank\.ru"),
    ("МТС Банк", "банк", r"\bмтс\s*-?\s*банк|mts\s*bank", r"mtsbank\.ru"),
    ("Совкомбанк / Халва", "банк", r"совкомбанк|\bхалв[аыуе]\b", r"sovcombank\.ru|halvacard"),
    ("Газпромбанк", "банк", r"газпромбанк", r"gazprombank\.ru"),
    ("Райффайзенбанк", "банк", r"райффайзен|raiffeisen", r"raiffeisen\.ru"),
    ("Ренессанс Кредит", "банк", r"ренессанс\s*кредит", r"rencredit\.ru"),
    ("Яндекс Сплит", "рассрочка", r"яндекс\s*сплит|сплит(ом)?\s+(от|в)\s+яндекс|yandex[\s_-]*split|оформить\s+сплит", r"split\.yandex"),
    ("Яндекс Пэй", "платёжный сервис", r"яндекс\s*(pay|пэй)|yandex[\s_-]*pay|ya_pay|я\s?пэй", r"pay\.yandex"),
    ("Подели", "рассрочка", r"«подели»|сервис\w*\s+подели|через\s+подели|podeli", r"podeli\.ru"),
    ("Мокка", "рассрочка", r"\bмокка\b|\bmokka\b", r"mokka\.ru"),
    ("ЮKassa / ЮMoney", "платёжный сервис", r"ю\s?kassa|юкасс|yookassa|ю\s?money|yoomoney", r"yookassa\.ru|yoomoney\.ru"),
    ("CloudPayments", "платёжный сервис", r"cloud\s?payments", r"cloudpayments\.ru"),
    ("Prodamus", "платёжный сервис", r"prodamus|продамус", r"prodamus|payform\.ru"),
    ("Robokassa", "платёжный сервис", r"robokassa|робокасс", r"robokassa"),
    ("PayKeeper", "платёжный сервис", r"paykeeper", r"paykeeper"),
    ("Lava", "платёжный сервис", r"lava\.top", r"lava\.top"),
    ("Stripe", "платёжный сервис", r"\bstripe\b", r"stripe\.com"),
    ("PayPal", "платёжный сервис", r"paypal", r"paypal\.com"),
    ("СБП", "СБП", r"\bсбп\b|систем\w*\s+быстрых\s+платежей|sbp[-_]logo|new_sbp_logo", r"qr\.nspk\.ru|sbp\.nspk"),
]
_BANKS = [(n, k, re.compile(t, re.I), re.compile(u, re.I) if u else None) for n, k, t, u in BANKS]
# Не терять незнакомые способы (хозяин: «замеряй все банки»): GetCourse подписывает каждый блок оплаты payment-system="…",
# картинки способов лежат в /img/payments/<имя>. Всё, что не узнали по списку, — «Другое: <имя>»
RAW_SYSTEM = re.compile(r"payment-system=\"([\w-]+)\"|/img/payments/([\w-]+?)(?:_logo|_oldpage|_new|v\d)*\.(?:png|svg|jpe?g)", re.I)
RAW_SKIP = {"narrow", "card", "bank_card", "default", "logo", "card_rf", "visa", "mastercard", "mir"}

PRICE = re.compile(r"(?:от\s*)?\d{1,3}(?:[\s  ]?\d{3})*(?:[.,]\d{1,2})?\s*(?:₽|руб\.?|рублей|р\.)", re.I)
INSTALLMENT = re.compile(r"рассрочк|долями|сплит|частями|кредит|/\s*мес|в\s+месяц|ежемесячн", re.I)
DEADLINE = re.compile(r"до\s+\d{1,2}\s+(январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|октябр|ноябр|декабр)|осталось|"
                      r"сгора|только\s+до|до\s+конца|последн\w+\s+(день|час|мест)|скидк\w+\s+.{0,20}до|повыш\w+\s+цен|таймер|"
                      r"\d+\s*(час|мин)\w*\s+(до|остал)", re.I)

# Ссылки, картинки и подписи на странице — в них логотипы банков («tinkoff-logo.svg», alt="Долями")
ASSETS_JS = """() => [...document.querySelectorAll('img,a,svg title,[aria-label],iframe')].map(e =>
  [e.getAttribute('src'), e.getAttribute('alt'), e.getAttribute('href'), e.getAttribute('aria-label'), e.textContent && e.tagName==='title' ? e.textContent : '']
  .filter(Boolean).join(' ')).join('\\n')"""


def detect(text: str = "", urls: list[str] | tuple = ()) -> list[str]:
    """Банки и платёжные сервисы в тексте страницы и адресах."""
    joined = "\n".join(urls)
    return [n for n, _, t, u in _BANKS if (text and t.search(text)) or (joined and u and u.search(joined))]


def raw_systems(html: str) -> list[str]:
    """Способы оплаты из разметки, которых нет в BANKS: «Другое: имя» (по payment-system и /img/payments/…)."""
    out = []
    for m in RAW_SYSTEM.finditer(html):
        name = (m.group(1) or m.group(2) or "").lower().strip("_-")
        if not name or name in RAW_SKIP or detect(f'{m.group(0)} payment-system="{name}" {name} /img/payments/{name}'):
            continue
        if (label := f"Другое: {name}") not in out:
            out.append(label)
    return out


def _lines(text: str, rx: re.Pattern, limit: int = 10) -> list[str]:
    out = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if 3 < len(line) < 220 and rx.search(line) and line not in out:
            out.append(line)
        if len(out) >= limit:
            break
    return out


def _read(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def pages(d: Path) -> list[dict]:
    """Открытые офферы разведки: [{dir, url, final_url, title, prices, installments, deadlines, banks, …}]"""
    if not (d / "offers").exists():
        return []
    return [{"dir": f"offers/{p.name}", **m} for p in sorted((d / "offers").iterdir())
            if p.is_dir() and (m := _read(p / "meta.json"))]


def opened_keys(d: Path) -> set[str]:
    return {normalize_url(m.get("url", "")) for m in pages(d)}


# Ссылка оплаты умерла к моменту открытия: 404 или заказ уже отменён (школа-Z — 10 старых ссылок с 404,
# Фабрика клонов — «Статус: Отменен»,). Способов оплаты и банков на такой странице нет
EXPIRED = re.compile(r"ошибка\s*#?\s*404|страница с таким адресом не найдена|статус:\s*отмен|заказ отмен|срок действия (ссылки|предложения) истёк|"
                     r"предложение (больше )?недоступно", re.I)


def wanted(inv: Investigation, url: str) -> bool:
    """Открывать ли эту ссылку: новая (без меток) и не больше MAX_OFFERS ЖИВЫХ страниц на разведку —
    мёртвые (404, отменённый заказ) места не занимают, иначе свежие ссылки школы больше не открылись бы."""
    ps = pages(inv.path)
    alive = [m for m in ps if not m.get("expired") and not m.get("error")]
    return (normalize_url(url) not in {normalize_url(m.get("url", "")) for m in ps} and len(alive) < MAX_OFFERS
            and len(ps) < MAX_TRIES)


async def collect(inv: Investigation, url: str, source: str = "") -> dict | None:
    """Открыть ссылку оплаты как агент (его сессия в кабинете школы) и сохранить страницу. Ничего не нажимаем."""
    if os.getenv("SCOUT_OFFERS", "1") != "1":  # 0 — ссылки оплаты только записываются в offers.json, не открываются
        return None
    async with _lock:
        if not wanted(inv, url):
            return None
        n = len(pages(inv.path)) + 1
        rel = f"offers/{n:02d}_{re.sub(r'[^a-zA-Z0-9.-]+', '-', urlparse(url).netloc or 'link').strip('-')[:40]}"
        out = inv.dir(rel)
        meta = {"url": url, "final_url": url, "title": "", "source": source, "ts": datetime.now().astimezone().isoformat(timespec="seconds")}
        (out / "meta.json").write_text(json.dumps({**meta, "pending": True}, ensure_ascii=False, indent=2), encoding="utf-8")
        requests: list[str] = []
        try:
            from .landing import DESKTOP, auto_scroll, safe_screenshot
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=HEADLESS)
                state = inv.path / "browser_state.json"
                ctx = await browser.new_context(**DESKTOP, locale="ru-RU",
                                                storage_state=str(state) if state.exists() else None)
                from .accounts import ensure_login
                if await ensure_login(ctx, url):  # кабинет школы: заказ встанет на агента, и страница оплаты откроется
                    await ctx.storage_state(path=str(state))
                page = await ctx.new_page()
                page.on("request", lambda r: requests.append(r.url))
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=20_000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(4000)  # платёжные виджеты дорисовываются после загрузки
                    meta["final_url"], meta["title"] = page.url, await page.title()
                    await auto_scroll(page)
                    html = await page.content()
                    (out / "page.html").write_text(html, encoding="utf-8")
                    await safe_screenshot(page, out / "screenshot.png")
                    texts, assets = [], []
                    for fr in page.frames:  # способы оплаты часто во фрейме платёжки
                        try:
                            texts.append(await fr.evaluate("document.body ? document.body.innerText : ''"))
                            assets.append(await fr.evaluate(ASSETS_JS))
                        except Exception:
                            continue
                    text = "\n".join(t for t in texts if t)
                    (out / "text.txt").write_text(text, encoding="utf-8")
                    meta["prices"] = list(dict.fromkeys(" ".join(m.group(0).split()) for m in PRICE.finditer(text)))[:15]
                    meta["installments"] = _lines(text, INSTALLMENT)
                    meta["deadlines"] = _lines(text, DEADLINE)
                    meta["banks"] = page_banks(text + "\n" + "\n".join(assets), html,
                                               [page.url, *requests, *[f.url for f in page.frames]])
                    meta["hosts"] = sorted({urlparse(u).netloc for u in requests if u.startswith("http")})[:60]
                    if EXPIRED.search(text):
                        meta["expired"] = True
                except Exception as e:
                    meta["error"] = str(e).splitlines()[0][:300]
                await browser.close()
        except Exception as e:
            log.exception("Оффер %s не открылся", url)
            meta["error"] = str(e).splitlines()[0][:300]
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        what = meta.get("title") or urlparse(meta["final_url"]).netloc
        extra = [", ".join(meta["prices"][:3])] if meta.get("prices") else []
        extra += [f"банки: {', '.join(meta['banks'])}"] if meta.get("banks") else []
        inv.log_event("offer", "opened" if not meta.get("error") else "error",
                      (f"Открыл страницу оплаты «{what}»" + (f" — {'; '.join(extra)}" if extra else "") + " (не оплачивал)")
                      if not meta.get("error") else f"Страница оплаты не открылась: {meta['error']}",
                      files=[f"{rel}/screenshot.png"] if (out / "screenshot.png").exists() else [], url=url)
        return meta


def _strip_code(html: str) -> str:
    return re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", html, flags=re.S | re.I)


def page_banks(text: str, html: str = "", urls: list[str] | tuple = ()) -> list[str]:
    """Способы оплаты на странице оплаты: текст + подписи картинок + разметка без скриптов (alt, src, payment-system)."""
    markup = _strip_code(html) if html else ""
    # Адреса подключённых скриптов и стилей платёжек (tpgc.terpay.ru, widget.cloudpayments.ru…): код выкидываем, адреса — оставляем
    srcs = re.findall(r"<(?:script|link)\b[^>]*?(?:src|href)=[\"']([^\"']+)", html or "", re.I)
    names = detect(text + "\n" + markup, [*urls, *srcs])
    return names + [r for r in raw_systems(markup) if r not in names]


LEGACY = {"Яндекс Сплит / Pay": "Яндекс Сплит", "Альфа-Банк": "Альфа-Банк / Alfa Pay"}  # старые имена в meta.json офферов
BANKS_VERSION = 3  # меняется, когда меняются правила, — кэш banks.json пересчитывается у всех разведок


def banks(d: Path) -> list[dict]:
    """Подключённые банки школы: [{name, kind, where: [«лендинг», «оплата: …»]}]. Кэш — banks.json."""
    sources = [d / "landing" / "page.html", d / "landing" / "text.txt", *sorted(d.glob("offers/*/meta.json")),
               *sorted(d.glob("webinar*/after_page.html"))]
    sig = [["v", BANKS_VERSION]] + [[str(p.relative_to(d)), p.stat().st_mtime] for p in sources if p.exists()]
    cache = d / "banks.json"
    cached = _read(cache)
    if cached and cached.get("sig") == sig:
        return cached["banks"]
    found: dict[str, set] = {}
    land = ""
    for p in sources[:2]:
        if p.exists():
            land += "\n" + (_strip_code(p.read_text(encoding="utf-8", errors="replace")) if p.suffix == ".html"
                            else p.read_text(encoding="utf-8", errors="replace"))
    for n in detect(land):
        found.setdefault(n, set()).add("лендинг")
    for m in pages(d):
        names = list(m.get("banks") or [])
        pdir = d / m["dir"]
        if (pdir / "page.html").exists():  # пересчёт по сохранённой странице: новые правила находят то, что раньше пропустили
            text = (pdir / "text.txt").read_text(encoding="utf-8", errors="replace") if (pdir / "text.txt").exists() else ""
            names += [n for n in page_banks(text, (pdir / "page.html").read_text(encoding="utf-8", errors="replace"),
                                            [m.get("final_url", ""), *[f"https://{h}/" for h in m.get("hosts", [])]]) if n not in names]
        for n in names:
            n = LEGACY.get(n, n)
            found.setdefault(n, set()).add(f"оплата: {m.get('title') or urlparse(m.get('final_url', '')).netloc}"[:80])
    # Страница продажи, куда комната увела после эфира (webinar*/after_page.html): там тоже форма оплаты (школа-C — TerPay)
    for ap in sorted(d.glob("webinar*/after_page.html")):
        try:
            for n in page_banks("", ap.read_text(encoding="utf-8", errors="replace")):
                found.setdefault(LEGACY.get(n, n), set()).add(f"после эфира: {ap.parent.name}")
        except Exception:
            continue
    kinds = {n: k for n, k, _, _ in BANKS}
    order = [n for n, *_ in BANKS] + sorted(n for n in found if n not in kinds)
    res = [{"name": n, "kind": kinds.get(n, "другое"), "where": sorted(found[n])} for n in order if n in found]
    try:
        cache.write_text(json.dumps({"sig": sig, "banks": res}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return res


DAILY_HOUR = 5  # ежедневное обновление банков — рано утром, до эфиров
HISTORY = None  # data/banks_history.jsonl: по строке в день {date, banks: {имя: школ}}


def _history_path():
    from .config import DATA_DIR
    return DATA_DIR / "banks_history.jsonl"


def snapshot() -> dict:
    """Пересчитать банки всех разведок и записать срез дня (для «что нового за сутки» во вкладке «🏦 Банки»)."""
    from .config import INVESTIGATIONS_DIR
    from .investigation import copy_of
    schools: dict[str, set] = {}
    for d in sorted(INVESTIGATIONS_DIR.iterdir()) if INVESTIGATIONS_DIR.exists() else []:
        if not d.is_dir() or copy_of(d):
            continue
        try:
            names = {b["name"] for b in banks(d)}
        except Exception:
            continue
        school = d.name.split("_", 2)[-1].removeprefix("www.")
        for n in names:
            schools.setdefault(n, set()).add(school)
    snap = {"date": datetime.now().strftime("%Y-%m-%d"), "at": datetime.now().isoformat(timespec="minutes"),
            "banks": {n: sorted(s) for n, s in sorted(schools.items())}}
    p = _history_path()
    lines = [l for l in (p.read_text(encoding="utf-8").splitlines() if p.exists() else []) if not l.startswith(f'{{"date": "{snap["date"]}"')]
    p.write_text("\n".join(lines[-120:] + [json.dumps(snap, ensure_ascii=False)]) + "\n", encoding="utf-8")
    return snap


def history() -> list[dict]:
    p = _history_path()
    out = []
    for l in (p.read_text(encoding="utf-8").splitlines() if p.exists() else []):
        try:
            out.append(json.loads(l))
        except Exception:
            continue
    return out


async def daily_loop():
    """Каждый день (хозяин): открыть новые ссылки оплаты из offers.json всех разведок, пересчитать банки, записать срез."""
    await asyncio.sleep(900)
    while True:
        now = datetime.now()
        last = history()[-1]["date"] if history() else ""
        if now.hour >= DAILY_HOUR and last != now.strftime("%Y-%m-%d"):
            try:
                await backfill(wait=False)
                await asyncio.to_thread(snapshot)
                log.info("Банки: ежедневное обновление готово")
            except Exception:
                log.exception("Банки: ежедневное обновление упало")
        await asyncio.sleep(1800)


async def backfill(wait: bool = True) -> None:
    """Ссылки оплаты из offers.json, которые ещё не открывали (старые и пришедшие без открытия), — открыть по одной."""
    from .config import INVESTIGATIONS_DIR
    if wait:
        await asyncio.sleep(300)  # после запуска службы сначала поднимаются комнаты эфиров
    for f in sorted(INVESTIGATIONS_DIR.glob("*/offers.json")):
        inv = Investigation(f.parent)
        for o in _read(f, []) or []:
            if o.get("url") and wanted(inv, o["url"]):
                try:
                    await collect(inv, o["url"], o.get("source", ""))
                except Exception:
                    log.exception("Оффер %s", o.get("url"))
