"""Лид-магниты: агент открывает ссылки из бота и сохраняет, что за ними.

Страница → HTML + скриншот + MHTML + текст. Файл (PDF и т.п.) → скачивается.
Google Таблицы / Документы / Презентации / Диск → дополнительно выгружаются файлом.
"""
import json
import re
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from .config import HEADLESS
from .investigation import Investigation
from .landing import DESKTOP, auto_scroll

# Ссылки, которые не являются лид-магнитами
SKIP_URL = re.compile(r"^(mailto:|tel:|tg:)|//(t\.me|telegram\.(me|dog))/|unsubscribe|отпис", re.I)

# Ссылки оплаты и заказа — НЕ открываем: в GetCourse и платёжках переход создаёт заказ на агента.
# Для разведки их достаточно записать (это офферы и трипвайеры конкурента).
PAY_URL = re.compile(
    r"createOfferDeal|/sales/shop|/pl/sales|/pay/|/payment|/checkout|/cart|/order|/oplata|/buy\b|/tariff"
    r"|yookassa|yoomoney|prodamus|payform|cloudpayments|tinkoff|tbank|robokassa|lava\.top|paykeeper|stripe|"
    r"payanyway|unitpay|getcourse\.ru/pl/sales", re.I)


def is_payment(url: str) -> bool:
    from urllib.parse import unquote
    return bool(PAY_URL.search(url) or PAY_URL.search(unquote(url)))

GOOGLE_EXPORTS = [
    (re.compile(r"docs\.google\.com/spreadsheets/d/([\w-]+)"), "https://docs.google.com/spreadsheets/d/{}/export?format=xlsx", "xlsx"),
    (re.compile(r"docs\.google\.com/document/d/([\w-]+)"), "https://docs.google.com/document/d/{}/export?format=docx", "docx"),
    (re.compile(r"docs\.google\.com/presentation/d/([\w-]+)"), "https://docs.google.com/presentation/d/{}/export/pptx", "pptx"),
    (re.compile(r"drive\.google\.com/(?:file/d/|open\?id=)([\w-]+)"), "https://drive.google.com/uc?export=download&id={}", ""),
]


def is_magnet(url: str) -> bool:
    return url.startswith("http") and not SKIP_URL.search(url)


def _slug(url: str) -> str:
    return re.sub(r"[^a-zA-Z0-9.-]+", "-", urlparse(url).netloc or "link").strip("-")[:40]


def _filename(headers: dict, fallback: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)', cd)
    if m:
        import unicodedata
        from urllib.parse import unquote
        name = unquote(m.group(1))
        try:  # заголовок пришёл в UTF-8, а прочитан как latin-1 — кириллица превращается в «Ð¸Ñ…»
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        name = unicodedata.normalize("NFC", name)
        return re.sub(r'[\\/:*?"<>|]+', "_", name)[:120]
    return fallback


async def collect(url: str, inv: Investigation, n: int, source: str = "") -> dict:
    rel = f"magnets/{n:02d}_{_slug(url)}"
    out = inv.dir(rel)
    meta = {"url": url, "final_url": url, "title": "", "kind": "page", "source": source, "files": []}
    downloads = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        # Открываем «как агент»: с сессией браузера после заявки (вход в GetCourse школы и т.п.)
        state = inv.path / "browser_state.json"
        ctx = await browser.new_context(**DESKTOP, locale="ru-RU", accept_downloads=True,
                                        storage_state=str(state) if state.exists() else None)
        # Есть логин/пароль от кабинета этой школы (из письма «Добро пожаловать») — входим, как ученик
        from .accounts import ensure_login
        if await ensure_login(ctx, url):
            meta["logged_in"] = True
            await ctx.storage_state(path=str(state))
        page = await ctx.new_page()
        page.on("download", lambda d: downloads.append(d))
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
        except Exception as e:
            if "Download is starting" not in str(e) and not downloads:
                meta["error"] = str(e).splitlines()[0]
        await page.wait_for_timeout(1500)

        # Прямой файл (PDF, архив…) — браузер отдал его как загрузку
        for d in downloads:
            name = re.sub(r'[\\/:*?"<>|]+', "_", d.suggested_filename)[:120] or "file"
            await d.save_as(out / name)
            meta["files"].append(f"{rel}/{name}")
            meta["kind"] = "file"

        if not downloads and not meta.get("error"):
            meta["final_url"] = page.url
            meta["title"] = await page.title()
            await auto_scroll(page)
            (out / "page.html").write_text(await page.content(), encoding="utf-8")
            await page.screenshot(path=out / "screenshot.png", full_page=True)
            try:
                cdp = await ctx.new_cdp_session(page)
                snap = await cdp.send("Page.captureSnapshot", {"format": "mhtml"})
                (out / "page.mhtml").write_text(snap["data"], encoding="utf-8")
            except Exception:
                pass
            (out / "text.txt").write_text(await page.evaluate("document.body.innerText"), encoding="utf-8")

            # Папка Google Диска: скачиваем файлы из неё (бонусы часто лежат именно так)
            if "drive.google.com/drive" in page.url and "/folders/" in page.url:
                meta["kind"] = "google"
                ids = await page.eval_on_selector_all(
                    "[data-id]", "els => [...new Set(els.map(e => e.dataset.id))].filter(i => i && i.length > 20)")
                for fid in ids[:15]:
                    try:
                        r = await ctx.request.get(f"https://drive.google.com/uc?export=download&id={fid}", timeout=120_000)
                        if r.ok and "text/html" not in r.headers.get("content-type", ""):
                            name = _filename(r.headers, f"{fid}.bin")
                            (out / name).write_bytes(await r.body())
                            meta["files"].append(f"{rel}/{name}")
                    except Exception as e:
                        log_err = f"Не скачался файл {fid}: {e}"
                        meta.setdefault("errors", []).append(log_err)

            # Google: выгружаем сам документ файлом (если он открыт по ссылке)
            for rx, tpl, ext in GOOGLE_EXPORTS:
                if m := rx.search(page.url):
                    meta["kind"] = "google"
                    try:
                        r = await ctx.request.get(tpl.format(m.group(1)), timeout=60_000)
                        ctype = r.headers.get("content-type", "")
                        if r.ok and "text/html" not in ctype:
                            name = _filename(r.headers, f"export.{ext or 'bin'}")
                            (out / name).write_bytes(await r.body())
                            meta["files"].append(f"{rel}/{name}")
                        else:
                            meta["error"] = "Документ закрыт — выгрузить файлом не вышло, сохранена страница"
                    except Exception as e:
                        meta["error"] = f"Выгрузка не удалась: {e}"
                    break
        await browser.close()

    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    what = meta["title"] or urlparse(meta["final_url"]).netloc
    files = [f.split("/")[-1] for f in meta["files"]]
    inv.log_event("magnet", meta["kind"], f"Собран лид-магнит: {what}" + (f" ({', '.join(files)})" if files else ""),
                  files=meta["files"] + ([f"{rel}/screenshot.png"] if (out / "screenshot.png").exists() else []),
                  url=url)
    return meta
