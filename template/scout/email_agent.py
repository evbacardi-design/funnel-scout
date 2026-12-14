"""Модуль «Почта»: читает ящик агента (IMAP) и раскладывает письма по разведкам.

- Входящие + Спам (рассылки часто падают в спам), раз в минуту
- письмо относится к разведке, если отправитель или ссылки в письме — с доменов этой воронки
- ссылки «эфир / подарок / гайд / войти…» собираются как лид-магниты, ссылка на бота — агент идёт в бота
- ящик открывается только на чтение: письма остаются непрочитанными
- письма, не относящиеся ни к одной разведке, не сохраняются (ящик может быть общим с личной почтой)
"""
import asyncio
import email
import imaplib
import json
import logging
import re
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from urllib.parse import urlparse

from .config import DATA_DIR, IMAP_HOST, IMAP_PASSWORD, IMAP_USER, INVESTIGATIONS_DIR
from .investigation import Investigation
from .landing import classify, parse_telegram
from . import autowebinar
from .autowebinar import is_webinar_link
from .magnets import is_payment

log = logging.getLogger("scout.email")

MAIL_DIR = DATA_DIR / "mail"
STATE = MAIL_DIR / "state.json"
POLL_SECONDS = 60

# Ссылки, ради которых письмо и шлют: на эфир, подарок, материалы, вход
# «Подтвердите e-mail»: без подтверждения школы (GetCourse) часто не шлют дальше письма с эфиром
CONFIRM_LINK = re.compile(r"подтвер\w*\s*(e-?mail|почт|адрес|эл)|confirm|verify|активир\w*\s*(аккаунт|почт)", re.I)
USEFUL_LINK = re.compile(r"эфир|вебинар|трансляц|подар|скача|забра|гайд|матриц|чек-?лист|войти|перейти|смотреть"
                         r"|запис|урок|бонус|материал|получить|telegram|телеграм|бот", re.I)
WEBINAR_TEXT = re.compile(r"эфир|вебинар|трансляц|подключиться|войти в комнату", re.I)
# Домены, которые есть у всех подряд — по ним письма с разведкой не сопоставляем
COMMON = {"getcourse.ru", "tilda.ws", "tildacdn.com", "t.me", "telegram.me", "google.com", "youtube.com", "youtu.be",
          "vk.com", "mavibot.site", "gmail.com", "yandex.ru", "mail.ru", "instagram.com", "whatsapp.com"}


def _dec(s) -> str:
    try:
        return str(make_header(decode_header(s or "")))
    except Exception:
        return s or ""


def _base(host: str) -> str:
    host = (host or "").lower().removeprefix("www.")
    return ".".join(host.split(".")[-2:])


def _slug(s: str) -> str:
    return re.sub(r"[^\wа-яё-]+", "-", s.lower(), flags=re.I).strip("-")[:40] or "letter"


def _bodies(msg) -> tuple[str, str]:
    html, text = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if part.get_content_disposition() == "attachment":
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            s = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        if ctype == "text/html" and not html:
            html = s
        elif ctype == "text/plain" and not text:
            text = s
    if not text and html:
        text = unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script).*?</\1>", "", html)))
        text = re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
    return html, text


def _links(html: str, text: str) -> list[dict]:
    out, seen = [], set()
    for href, inner in re.findall(r'(?is)<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html):
        href = unescape(href).strip()
        label = unescape(re.sub(r"<[^>]+>", " ", inner)).strip()
        label = re.sub(r"\s+", " ", label)[:120]
        if href.startswith("http") and href not in seen:
            seen.add(href)
            out.append({"url": href, "text": label})
    for m in re.finditer(r"https?://[^\s<>\"'()\[\]]+", text):
        u = m.group().rstrip(".,;:!?")
        if u not in seen:
            seen.add(u)
            # Текстовое письмо: «Войти на вебинар [https://…]» — подпись = текст перед ссылкой в той же строке
            before = text[max(0, m.start() - 120):m.start()].rsplit("\n", 1)[-1]
            label = re.sub(r"\s+", " ", re.split(r"https?://\S+|\]", before)[-1]).strip(" [(:—-")[:120]
            out.append({"url": u, "text": label})
    return out


async def _confirm_email(inv: Investigation, url: str, subject: str):
    """Подтверждаем почту, как человек: открываем ссылку в браузере агента (с сессией после заявки)."""
    from playwright.async_api import async_playwright
    from .accounts import ensure_login
    from .config import HEADLESS
    from .landing import DESKTOP
    state = inv.path / "browser_state.json"
    out = inv.dir("email")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=HEADLESS)
            ctx = await browser.new_context(**DESKTOP, locale="ru-RU",
                                            storage_state=str(state) if state.exists() else None)
            await ensure_login(ctx, url)
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            await page.screenshot(path=out / "email_confirmed.png")
            final = page.url
            await ctx.storage_state(path=str(state))
            await browser.close()
        inv.log_event("email", "confirm", f"Агент подтвердил почту по ссылке из письма «{subject[:60]}»",
                      url=final, files=["email/email_confirmed.png"])
    except Exception as e:
        log.exception("Подтверждение почты не удалось")
        inv.log_event("email", "error", f"Почту подтвердить не удалось: {str(e).splitlines()[0][:150]}")


def _resolve(url: str, hops: int = 8) -> str:
    """Куда на самом деле ведёт ссылка из письма (рассылки прячут ссылки за трекерами кликов).
    Идём по редиректам вручную и останавливаемся на Telegram — его открывать не нужно."""
    import urllib.error
    import urllib.request

    class NoFollow(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(NoFollow)
    for _ in range(hops):
        # GetCourse открывает бота через свою страницу /opentelegram/<бот>?start=… — это и есть ссылка на бота
        if m := re.search(r"/opentelegram/(\w+)\?(?:.*&)?start=([^&#]+)", url):
            return f"https://t.me/{m.group(1)}?start={m.group(2)}"
        if not url.startswith("http") or classify(url, "") == "telegram" or is_payment(url):
            return url  # на оплату не переходим: в GetCourse это создаёт заказ на агента
        # Трекер кликов, у которого цель прямо в параметре (…/track?url=https://t.me/…) — берём её сразу
        from urllib.parse import parse_qs, urlparse as _up
        q = parse_qs(_up(url).query)
        target = next((q[k][0] for k in ("url", "u", "redirect", "to", "target", "link") if k in q
                       and q[k][0].startswith("http")), None)
        if target and _up(target).hostname != _up(url).hostname:
            url = target
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                                 "AppleWebKit/537.36 Chrome/130 Safari/537.36"})
        try:
            with opener.open(req, timeout=15) as r:
                body = r.read(200_000).decode("utf-8", "replace")
            # Редирект через страницу: <meta http-equiv=refresh> или location = '…'
            m = (re.search(r'(?i)http-equiv=["\']?refresh["\']?[^>]*url=([^"\'>]+)', body)
                 or re.search(r'(?:location\.href|location\.replace\(|location)\s*=?\s*["\']([^"\']+)["\']', body))
            if not m:
                return url
            nxt = unescape(m.group(1)).strip()
        except urllib.error.HTTPError as e:
            nxt = e.headers.get("Location") if 300 <= e.code < 400 else None
            if not nxt:
                return url
            try:  # заголовок Location приходит как UTF-8, а Python читает его как latin-1 → «Ð¢ÐµÑ…»
                nxt = nxt.encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
        except Exception:
            return url
        from urllib.parse import urljoin
        url = urljoin(url, nxt)
    return url


class MailAgent:
    def __init__(self, agent):
        self.agent = agent  # берём agent.tg каждый раз — Telegram может переподключиться
        self.error = ""
        self.ready = False
        self.received = 0
        self.last_check = None

    def status(self) -> dict:
        return {"ready": self.ready, "user": IMAP_USER, "error": self.error, "received": self.received,
                "last_check": self.last_check}

    async def run(self):
        if not (IMAP_USER and IMAP_PASSWORD):
            self.error = "Не заполнены IMAP_USER и IMAP_PASSWORD в .env"
            return
        MAIL_DIR.mkdir(parents=True, exist_ok=True)
        from .accounts import backfill
        await asyncio.to_thread(backfill)  # доступы из писем, полученных раньше
        while True:
            try:
                for folder, uid, raw in await asyncio.to_thread(self._fetch_new):
                    await self._route(folder, uid, raw)
                self.ready, self.error = True, ""
                self.last_check = datetime.now().isoformat(timespec="seconds")
            except imaplib.IMAP4.error as e:
                self.ready = False
                self.error = f"Почта не пускает: {e}. Проверь пароль приложения в .env"
                log.warning(self.error)
            except Exception as e:
                self.ready = False
                self.error = f"Ошибка почты: {e}"
                log.exception("Ошибка почты")
            await asyncio.sleep(POLL_SECONDS)

    # ---------- IMAP (в отдельном потоке — imaplib блокирующий) ----------
    def _fetch_new(self) -> list[tuple[str, int, bytes]]:
        state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        M = imaplib.IMAP4_SSL(IMAP_HOST)
        M.login(IMAP_USER, IMAP_PASSWORD)
        folders = ["INBOX"]
        typ, boxes = M.list()
        for b in boxes or []:
            line = b.decode("utf-8", "replace")
            if "\\Junk" in line:  # Спам — имя папки зависит от языка ящика, ищем по флагу
                folders.append(re.search(r'"([^"]+)"\s*$', line).group(1) if '"' in line else line.split()[-1])

        out = []
        since = (datetime.now() - timedelta(days=3)).strftime("%d-%b-%Y")
        for folder in folders:
            if M.select(f'"{folder}"', readonly=True)[0] != "OK":
                continue
            last = state.get(folder, 0)
            query = f"UID {last + 1}:*" if last else f'(SINCE "{since}")'
            typ, data = M.uid("search", None, query)
            uids = [int(x) for x in (data[0] or b"").split() if int(x) > last]
            for u in uids[-100:]:
                typ, d = M.uid("fetch", str(u), "(RFC822)")
                if d and d[0] and isinstance(d[0], tuple):
                    out.append((folder, u, d[0][1]))
            if uids:
                state[folder] = max(uids)
        M.logout()
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    # ---------- Раскладка ----------
    def _domains(self, d) -> set[str]:
        urls = []
        for rel, keys in (("meta.json", ["source_url"]), ("landing/links.json", ["final_url"])):
            p = d / rel
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                urls += [data.get(k, "") for k in keys]
        for rel in ("form/submit.json", "webinar/checkin/submit.json"):
            p = d / rel
            if p.exists():
                urls += json.loads(p.read_text(encoding="utf-8")).get("chain", [])
        return {_base(urlparse(u).hostname or "") for u in urls if u.startswith("http")} - COMMON - {""}

    def _match(self, sender: str, links: list[dict], date: datetime) -> Investigation | None:
        sender_base = _base(sender.split("@")[-1])
        link_bases = {_base(urlparse(l["url"]).hostname or "") for l in links} - COMMON
        for d in sorted((p for p in INVESTIGATIONS_DIR.iterdir() if p.is_dir()), reverse=True):  # новые первыми
            try:
                meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                created = datetime.fromisoformat(meta["created_at"])
            except Exception:
                continue
            if meta.get("copy_of"):
                continue  # папка-ссылка другого участника — письмо пишется в оригинал
            if date < created - timedelta(minutes=10):
                continue  # письмо пришло раньше, чем агент оставил заявку
            doms = self._domains(d)
            if sender_base in doms or link_bases & doms:
                return Investigation(d)
        return None

    async def _route(self, folder: str, uid: int, raw: bytes):
        msg = email.message_from_bytes(raw)
        name, addr = parseaddr(_dec(msg.get("From")))
        subject = _dec(msg.get("Subject")) or "(без темы)"
        try:
            date = parsedate_to_datetime(msg.get("Date")).astimezone().replace(tzinfo=None)
        except Exception:
            date = datetime.now()
        html, text = _bodies(msg)
        links = _links(html, text)

        inv = self._match(addr, links, date)
        if not inv:
            return  # письмо не из воронки — личную почту не сохраняем
        base = inv.path / "email"
        base.mkdir(parents=True, exist_ok=True)
        msg_id = (msg.get("Message-ID") or f"{folder}:{uid}").strip()
        for p in base.glob("*/meta.json"):
            if json.loads(p.read_text(encoding="utf-8")).get("message_id") == msg_id:
                return  # это письмо уже сохранено

        # Раскрываем трекеры кликов у ссылок с текстом — среди них «Перейти в бота», «Смотреть эфир»
        to_resolve = [l for l in links if l["text"] and not re.search(r"отпис|unsubscribe", l["url"] + l["text"], re.I)]
        for l in to_resolve[:12]:
            l["final"] = await asyncio.to_thread(_resolve, l["url"])
        n = len([p for p in base.iterdir() if p.is_dir()]) + 1
        out = base / f"{n:02d}_{_slug(subject)}"
        out.mkdir(parents=True, exist_ok=True)
        (out / "message.eml").write_bytes(raw)
        if html:
            # <base target> — ссылки из письма открываются в новой вкладке, а не внутри панели
            (out / "body.html").write_text('<meta charset="utf-8"><base target="_blank">' + html, encoding="utf-8")
        (out / "body.txt").write_text(text, encoding="utf-8")
        meta = {"message_id": msg_id, "folder": folder, "uid": uid, "from_name": name, "from": addr, "subject": subject,
                "date": date.isoformat(timespec="seconds"), "spam": folder != "INBOX",
                "preview": re.sub(r"\s+", " ", text)[:300], "links": links[:80]}
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        self.received += 1
        log.info("Письмо от %s → %s", addr, inv.path.name)

        # Письмо «Добро пожаловать» с логином и паролем от кабинета школы — запоминаем (пароль не логируем)
        from .accounts import remember_from_email
        if host := remember_from_email(text, [l.get("final") or l["url"] for l in links], subject, html):
            (out / ".private").touch()  # в письме пароль агента — на открытый Google Диск не выгружаем
            inv.log_event("email", "account", f"Получен доступ к кабинету школы ({host}) — агент сможет входить как ученик")

        rel = out.relative_to(inv.path).as_posix()
        inv.log_event("email", "received", f"Письмо{' (в спаме)' if meta['spam'] else ''} от {name or addr}: {subject}",
                      files=[f"{rel}/body.html" if html else f"{rel}/body.txt"])

        if confirm := next((l for l in links if CONFIRM_LINK.search(l["text"]) and not is_payment(l["url"])), None):
            asyncio.create_task(_confirm_email(inv, confirm["url"], subject))

        tg = self.agent.tg
        for l in links:
            u = l.get("final") or l["url"]
            # Ссылка на бота в письме — заходим, если в этой разведке агент ещё не в боте
            if classify(u, "") == "telegram" and parse_telegram(u).get("is_bot"):
                if tg.ready and not (inv.path / "telegram" / "state.json").exists():
                    b = parse_telegram(u)
                    inv.log_event("email", "bot_link", f"В письме ссылка на бота @{b['username']} — агент идёт в бота")
                    await tg.start_bot(inv, b["username"], b.get("start", ""))
                elif classify(u, "") == "telegram" and tg.ready:
                    # Канал школы («Залетайте в канал с плюшками 👇 t.me/+…») — вступаем при любой подписи:
                    # туда кидают вход на эфир (школа-S — без канала агент ссылку на эфир не видел)
                    tg.collect_later(inv, u, source=f"письмо «{subject[:60]}»")
                continue
            if is_payment(u) and tg.ready:  # «Оплатить / Забронировать место» — страница оплаты (offers)
                tg.collect_later(inv, u, source=f"письмо «{subject[:60]}»")
                continue
            if is_webinar_link(u, l["text"], f"{subject} {text[:2000]}"):
                autowebinar.schedule(inv, u, context=f"{subject} {text[:3000]} {l['text']}",
                                     source=f"письма «{subject[:60]}»", sent_at=date)
        if tg.ready:
            useful = [l for l in links if USEFUL_LINK.search(l["text"]) and not re.search(r"отпис|unsubscribe", l["text"], re.I)]
            for l in useful[:5]:
                u = l.get("final") or l["url"]
                if is_webinar_link(u, l["text"], f"{subject} {text[:2000]}"):
                    continue  # это вход на эфир — им занимается автозапись
                if classify(u, "") != "telegram" or not parse_telegram(u).get("is_bot"):
                    tg.collect_later(inv, u, source=f"письмо «{subject[:60]}»")
