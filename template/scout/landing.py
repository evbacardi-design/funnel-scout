"""Модуль «Лендинг»: сохранить страницу целиком и найти, куда она ведёт клиента."""
import asyncio
import logging
import re
from urllib.parse import parse_qs, urljoin, urlparse

from playwright.async_api import Page, async_playwright

from .config import HEADLESS
from .investigation import Investigation

log = logging.getLogger("scout.landing")

# Куда может вести лендинг. Порядок важен: первое совпадение — тип ссылки.
LINK_TYPES = [
    ("email", re.compile(r"^mailto:", re.I)),
    ("phone", re.compile(r"^tel:", re.I)),
    ("telegram", re.compile(r"^tg://|//(t\.me|telegram\.me|telegram\.dog)/", re.I)),
    ("instagram", re.compile(r"//(www\.)?instagram\.com/", re.I)),
    ("youtube", re.compile(r"//((www|m)\.)?(youtube\.com|youtu\.be)/", re.I)),
    ("whatsapp", re.compile(r"//(wa\.me|api\.whatsapp\.com|chat\.whatsapp\.com)/", re.I)),
    ("vk", re.compile(r"//(m\.)?vk\.(com|ru|me)/", re.I)),
    ("bizon365", re.compile(r"bizon365\.ru", re.I)),
    # GetCourse часто живёт на своём домене школы, но пути у него узнаваемые
    ("getcourse", re.compile(r"getcourse\.ru|/pl/(lite|teach|webinar|sales|cms)|gcEmbed", re.I)),
]

PLATFORM_HINTS = {
    "getcourse": re.compile(r"getcourse\.ru|/pl/lite/|gcEmbedOnLoad|gc-", re.I),
    "bizon365": re.compile(r"bizon365\.ru", re.I),
    "tilda": re.compile(r"tildacdn\.com|tilda\.ws", re.I),
    "taplink": re.compile(r"taplink\.(cc|at|ru)", re.I),
}

DESKTOP = {"viewport": {"width": 1440, "height": 900}}
MOBILE_DEVICE = "iPhone 13"


def _base_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return ".".join(host.split(".")[-2:])


def classify(href: str, site_url: str) -> str:
    for kind, rx in LINK_TYPES[:2]:  # mailto/tel
        if rx.search(href):
            return kind
    # Платформы школ часто живут на поддомене самого сайта (university.site.ru/pl/…) — это не «внутренняя» ссылка
    for kind, rx in LINK_TYPES:
        if kind in ("bizon365", "getcourse") and rx.search(href):
            return kind
    # Ссылки на этот же сайт (меню, блог, политика) — не каналы воронки
    if href.startswith("http") and _base_domain(href) == _base_domain(site_url):
        return "internal"
    for kind, rx in LINK_TYPES[2:]:
        if rx.search(href):
            return kind
    return "other"


def parse_telegram(href: str) -> dict:
    """t.me/somebot?start=promo → {'username': 'somebot', 'start': 'promo'}"""
    u = urlparse(href)
    if u.scheme == "tg":
        q = parse_qs(u.query)
        return {"username": (q.get("domain") or [""])[0], "start": (q.get("start") or [""])[0]}
    parts = [p for p in u.path.split("/") if p]
    username = parts[0] if parts else ""
    q = parse_qs(u.query)
    return {
        "username": username,
        "start": (q.get("start") or [""])[0],
        "is_bot": username.lower().endswith("bot"),
    }


async def auto_scroll(page: Page, max_steps: int = 60):
    """Прокрутить до конца, чтобы подгрузились ленивые блоки и картинки."""
    for _ in range(max_steps):
        at_bottom = await page.evaluate(
            "() => { window.scrollBy(0, window.innerHeight);"
            " return window.innerHeight + window.scrollY >= document.body.scrollHeight - 5; }"
        )
        await page.wait_for_timeout(300)
        if at_bottom:
            break
    await page.evaluate("window.scrollTo(0, 0)")
    await page.wait_for_timeout(500)


async def safe_screenshot(page: Page, path, full_page: bool = True) -> bool:
    """Скриншот не должен ронять разведку: длинная страница на занятом сервере (идут эфиры)
    снимается дольше 30 с — даём больше времени, потом хотя бы первый экран."""
    try:
        await page.screenshot(path=path, full_page=full_page, timeout=120_000)
        return True
    except Exception as e:
        log.warning("Скриншот %s не снялся целиком: %s", path, str(e).splitlines()[0])
    try:
        await page.screenshot(path=path, timeout=30_000)
        return True
    except Exception as e:
        log.warning("Скриншот %s не снялся: %s", path, str(e).splitlines()[0])
        return False


EXTRACT_JS = """
() => {
  // Текст элемента без вложенных <style>/<script> (Tilda кладёт CSS прямо в кнопки)
  const clean = el => { const c = el.cloneNode(true); c.querySelectorAll('style,script').forEach(s => s.remove());
                        return (c.textContent || '').replace(/\\s+/g, ' ').trim(); };
  const links = [...document.querySelectorAll('a[href]')].map(a => ({
    href: a.getAttribute('href'), text: (clean(a) || a.title || '').slice(0, 200)
  }));
  const forms = [...document.querySelectorAll('form')].map(f => {
    const fields = [];
    for (const i of f.querySelectorAll('input, textarea, select')) {
      if (i.type === 'hidden' || i.type === 'submit') continue;
      if (i.type === 'radio' || i.type === 'checkbox') {
        const label = (i.closest('label') && clean(i.closest('label'))) || i.value;
        const prev = fields.find(x => x.name === i.name && x.type === i.type);
        if (prev) { prev.options.push(label); continue; }
        fields.push({ name: i.name, type: i.type, placeholder: '', options: [label] });
        continue;
      }
      fields.push({ name: i.name, type: i.type || i.tagName.toLowerCase(), placeholder: i.placeholder || '' });
    }
    return {
      action: f.getAttribute('action') || '', method: (f.method || 'get').toLowerCase(), fields,
      // Tilda: куда отправят клиента после отправки формы
      success_url: f.dataset.successUrl || f.closest('[data-success-url]')?.dataset.successUrl || '',
    };
  });
  const iframes = [...document.querySelectorAll('iframe[src]')].map(f => f.src);
  // Кнопки-ссылки, которые никуда не ведут, а открывают окно с формой (школа-L 29.10:
  // <a href="#" data-open-gc-widget>Записаться через Telegram</a>) — тоже кнопки
  const buttons = [...document.querySelectorAll('button, [role=button], .t-btn, .tn-atom__button, a[href="#"], a[href^="javascript"]')]
    .map(clean).filter(Boolean).slice(0, 100);
  return { title: document.title, links, forms, iframes, buttons, text: document.body.innerText };
}
"""

# Где заканчивается раскрутка цепочки — дальше уже канал воронки
FINAL_TYPES = {"telegram", "whatsapp", "vk", "instagram", "youtube", "bizon365", "getcourse"}


async def follow_chain(browser, url: str, timeout_ms: int = 15_000) -> list[str]:
    """Пройти по редиректам (HTTP и JS) от url, пока не упрёмся в канал воронки.

    Возвращает цепочку адресов. Запросы в Telegram/WhatsApp не выполняются —
    достаточно увидеть адрес.
    """
    chain: list[str] = [url]
    done = asyncio.Event()

    def note(u: str):
        if u and u != chain[-1] and not u.startswith(("about:", "data:", "chrome-error:")):
            chain.append(u)
            if classify(u, url) in FINAL_TYPES or u.startswith("tg:"):
                done.set()

    ctx = await browser.new_context(locale="ru-RU")
    page = await ctx.new_page()
    page.on("request", lambda r: r.is_navigation_request() and r.frame == page.main_frame and note(r.url))
    page.on("framenavigated", lambda f: f == page.main_frame and note(f.url))
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass  # переход на tg:// или t.me часто обрывает загрузку — это нормально
    try:
        await asyncio.wait_for(done.wait(), timeout=timeout_ms / 1000)
    except asyncio.TimeoutError:
        pass
    # Финальная страница Telegram сама содержит ссылку tg://resolve?…&start=…
    if not done.is_set():
        try:
            for href in await page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                if classify(href, url) in FINAL_TYPES:
                    note(href)
                    break
        except Exception:
            pass
    await ctx.close()
    return chain


async def scout_landing(url: str, inv: Investigation) -> dict:
    out = inv.dir("landing")
    requests: list[str] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)

        # --- Десктоп: основной снимок ---
        ctx = await browser.new_context(**DESKTOP, locale="ru-RU")
        page = await ctx.new_page()
        page.on("request", lambda r: requests.append(r.url))

        response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass  # у некоторых сайтов сеть не затихает никогда (чаты, счётчики)
        await auto_scroll(page)

        if response:
            (out / "raw.html").write_bytes(await response.body())
        (out / "page.html").write_text(await page.content(), encoding="utf-8")
        await safe_screenshot(page, out / "desktop.png")

        # MHTML — вся страница с картинками и стилями в одном файле, открывается в браузере
        cdp = await ctx.new_cdp_session(page)
        snapshot = await cdp.send("Page.captureSnapshot", {"format": "mhtml"})
        (out / "page.mhtml").write_text(snapshot["data"], encoding="utf-8")

        data = await page.evaluate(EXTRACT_JS)
        # Формы и ссылки во фреймах (виджеты GetCourse и т.п.)
        for frame in page.frames[1:]:
            try:
                fd = await frame.evaluate(EXTRACT_JS)
            except Exception:
                continue
            for f in fd["forms"]:
                f["frame"] = frame.url
                if f["action"] and not f["action"].startswith("http"):
                    f["action"] = urljoin(frame.url, f["action"])
            data["forms"] += fd["forms"]
            data["links"] += [l for l in fd["links"] if l["href"] and l["href"].startswith(("http", "tg:"))]
        if not any(f["fields"] for f in data["forms"]):
            # Форма появляется только после кнопки «Участвовать» (окно с виджетом) — открываем и читаем ещё раз
            from .form import open_lazy_form
            try:
                if await open_lazy_form(page):
                    for frame in page.frames:
                        try:
                            fd = await frame.evaluate(EXTRACT_JS)
                        except Exception:
                            continue
                        for f in fd["forms"]:
                            f["frame"] = "" if frame == page.main_frame else frame.url
                            f["lazy"] = True
                            if f["action"] and not f["action"].startswith("http"):
                                f["action"] = urljoin(frame.url, f["action"])
                        data["forms"] += fd["forms"]
                    await safe_screenshot(page, out / "form_popup.png", full_page=False)
            except Exception:
                log.exception("Не удалось открыть окно с формой")
        final_url = page.url
        await ctx.close()

        # --- Мобильная версия: лендинги под рилсы часто свёрстаны под телефон ---
        ctx = await browser.new_context(**p.devices[MOBILE_DEVICE], locale="ru-RU")
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        await auto_scroll(page)
        await safe_screenshot(page, out / "mobile.png")
        await ctx.close()

        # --- Раскрутка: куда реально попадёт клиент после формы / по кнопке ---
        targets = list(dict.fromkeys(f["success_url"] for f in data["forms"] if f.get("success_url")))
        chains = []
        for t in targets:
            chain = await follow_chain(browser, urljoin(final_url, t))
            chains.append({"from": "form_success", "chain": chain})

        await browser.close()

    (out / "text.txt").write_text(data.pop("text"), encoding="utf-8")

    # Разбираем ссылки
    seen, links = set(), []
    for link in data["links"]:
        href = link["href"]
        if not href or href.startswith(("#", "javascript:")):
            continue
        full = href if href.startswith(("tg:", "mailto:", "tel:")) else urljoin(final_url, href)
        if full in seen:
            continue
        seen.add(full)
        item = {"url": full, "text": link["text"], "type": classify(full, final_url)}
        if item["type"] == "telegram":
            item["telegram"] = parse_telegram(full)
        links.append(item)

    for src in data["iframes"]:
        if src not in seen:
            seen.add(src)
            links.append({"url": src, "text": "[iframe]", "type": classify(src, final_url)})

    data["forms"] = [f for f in data["forms"] if f["fields"]]

    # Конец каждой цепочки — тоже ссылка воронки (например, бот после формы)
    for c in chains:
        end = c["chain"][-1]
        c["type"] = classify(end, final_url)
        if c["type"] == "telegram":
            c["telegram"] = parse_telegram(end)

    platforms = sorted(
        name for name, rx in PLATFORM_HINTS.items()
        if any(rx.search(u) for u in requests + [final_url])
    )

    result = {
        "url": url,
        "final_url": final_url,
        "title": data["title"],
        "platforms": platforms,
        "links": links,
        "forms": data["forms"],
        "chains": chains,
        "buttons": data["buttons"],
    }
    inv.write_json("landing/links.json", result)
    (out / "requests.txt").write_text("\n".join(requests), encoding="utf-8")
    (out / "summary.md").write_text(render_summary(result), encoding="utf-8")

    inv.log_event(
        "landing", "visit", f"Открыт лендинг «{data['title']}»",
        files=["landing/desktop.png", "landing/mobile.png", "landing/page.mhtml"],
        url=final_url,
    )
    for c in chains:
        inv.log_event("landing", "redirect_chain", f"После формы клиент попадает в {c['type']}: {c['chain'][-1]}",
                      chain=c["chain"])
    return result


def render_summary(r: dict) -> str:
    lines = [f"# {r['title'] or 'Без заголовка'}", "", f"- Ссылка: {r['url']}"]
    if r["final_url"] != r["url"]:
        lines.append(f"- После редиректов: {r['final_url']}")
    lines.append(f"- Платформы: {', '.join(r['platforms']) or 'не определены'}")
    lines.append("")

    important = [l for l in r["links"] if l["type"] not in ("other", "internal")]
    lines.append("## Куда ведёт клиента")
    if not important:
        lines.append("Внешних каналов не найдено.")
    for l in important:
        extra = ""
        if tg := l.get("telegram"):
            extra = f" — @{tg['username']}" + (f", start=`{tg['start']}`" if tg["start"] else "")
        lines.append(f"- **{l['type']}**: {l['url']}{extra} ({l['text'] or 'без текста'})")
    lines.append("")

    lines.append(f"## Формы ({len(r['forms'])})")
    for f in r["forms"]:
        lines.append(f"- `{f['method'].upper()} {f['action'] or '(тот же адрес)'}`")
        for x in f["fields"]:
            label = x["name"] or x["placeholder"] or x["type"]
            opts = f": {' / '.join(x['options'])}" if x.get("options") else ""
            lines.append(f"  - {label} ({x['type']}){opts}")
        if f.get("success_url"):
            lines.append(f"  - После отправки → {f['success_url']}")
    lines.append("")

    if r.get("chains"):
        lines.append("## Цепочки переходов")
        for c in r["chains"]:
            lines.append("- " + "\n  → ".join(c["chain"]))
            if tg := c.get("telegram"):
                lines.append(f"  - **Итог: бот @{tg['username']}**" + (f", start=`{tg['start']}`" if tg["start"] else ""))
        lines.append("")

    if r["buttons"]:
        lines.append("## Кнопки")
        lines.extend(f"- {b}" for b in dict.fromkeys(r["buttons"]))
    return "\n".join(lines) + "\n"


def run(url: str) -> Investigation:
    inv = Investigation.create(url)
    asyncio.run(scout_landing(url, inv))
    return inv
