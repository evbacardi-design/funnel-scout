"""Кабинеты агента в школах (GetCourse и т.п.): логин и пароль приходят в письме «Добро пожаловать».

Зачем: часть воронки открывается только залогиненному ученику — привязка Telegram к аккаунту
(«Чтобы использовать бота, вы должны авторизоваться»), личные материалы, комната эфира GetCourse.

data/accounts.json: {"school.example": {"login": "...", "password": "...", "from": "тема письма"}}
Пароли никуда не выводятся: ни в журнал событий, ни в панель.
"""
import json
import logging
import re
from collections import Counter
from urllib.parse import urlparse

from .config import DATA_DIR, INVESTIGATIONS_DIR

log = logging.getLogger("scout.accounts")
ACCOUNTS = DATA_DIR / "accounts.json"

LOGIN_RX = re.compile(r"(?:ваш\s+)?(?:логин|login|e-?mail для входа)\s*[:\-]?\s*([\w.+-]+@[\w-]+\.[\w.]+)", re.I)
PASS_RX = re.compile(r"(?:ваш\s+)?(?:пароль|password)\s*[:\-]\s*(\S{4,64})", re.I)
SKIP_HOSTS = re.compile(r"t\.me|vk\.com|youtube|google|faq\.|unsubscribe", re.I)


def _load() -> dict:
    return json.loads(ACCOUNTS.read_text(encoding="utf-8")) if ACCOUNTS.exists() else {}


def remember_from_email(text: str, links: list[str], subject: str = "", html_body: str = "") -> str | None:
    """Найти в письме логин/пароль от кабинета и запомнить для домена школы. Возвращает домен.
    Пароль берём и из текстовой, и из HTML-версии: в GetCourse они бывают разными (верный — в HTML)."""
    import html as html_mod
    html_text = html_mod.unescape(re.sub(r"<[^>]+>", " ", html_body)) if html_body else ""
    ml = LOGIN_RX.search(text) or LOGIN_RX.search(html_text)
    passwords = [m.group(1).rstrip(".,;") for src in (html_text, text) for m in PASS_RX.finditer(src)]
    passwords = list(dict.fromkeys(passwords))
    if not (ml and passwords):
        return None
    # Домен кабинета — «войти по адресу https://my.school.ru/my» или самый частый домен ссылок письма
    m = re.search(r"по адресу\s+(https?://\S+)", text, re.I)
    hosts = [urlparse(m.group(1)).hostname] if m else []
    hosts += [h for h, _ in Counter(urlparse(u).hostname for u in links
                                    if u.startswith("http") and not SKIP_HOSTS.search(u)).most_common(1)]
    host = next((h for h in hosts if h), None)
    if not host:
        return None
    acc = _load()
    if acc.get(host, {}).get("verified"):
        return host  # уже есть проверенный входом пароль — не затираем
    acc[host] = {"login": ml.group(1).lower(), "password": passwords[0], "candidates": passwords, "from": subject[:100]}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ACCOUNTS.write_text(json.dumps(acc, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        ACCOUNTS.chmod(0o600)
    except Exception:
        pass
    log.info("Запомнил доступ к кабинету %s (из письма «%s»)", host, subject[:60])
    return host


def get(url: str) -> tuple[str, dict] | None:
    host = urlparse(url).hostname or ""
    acc = _load()
    if host in acc:
        return host, acc[host]
    return None


def backfill():
    """Письма, пришедшие до появления этой функции — достаём из них доступы."""
    if not INVESTIGATIONS_DIR.exists():
        return
    for meta in INVESTIGATIONS_DIR.glob("*/email/*/meta.json"):
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
            text = (meta.parent / "body.txt").read_text(encoding="utf-8")
            h = meta.parent / "body.html"
            if remember_from_email(text, [l.get("final") or l["url"] for l in m.get("links", [])], m.get("subject", ""),
                                   h.read_text(encoding="utf-8") if h.exists() else ""):
                (meta.parent / ".private").touch()  # письмо с паролем — не на открытый Диск
        except Exception:
            continue


async def ensure_login(ctx, url: str) -> bool:
    """Войти в кабинет школы в этом браузере, если для её домена есть логин и пароль. True — вошли."""
    found = get(url)
    if not found:
        return False
    host, cred = found
    page = await ctx.new_page()
    try:
        for pw in dict.fromkeys([cred["password"], *cred.get("candidates", [])]):
            await page.goto(f"https://{host}/cms/system/login", wait_until="domcontentloaded", timeout=40_000)
            await page.wait_for_timeout(1500)
            if "login" not in page.url:
                return True  # уже в кабинете
            # На странице две формы (вход и регистрация) — заполняем только видимые поля
            await page.locator("input[name=email]:visible, input[type=email]:visible").first.fill(cred["login"])
            await page.locator("input[type=password]:visible").first.fill(pw)
            await page.locator("button:visible", has_text="Войти").first.click()
            await page.wait_for_timeout(5000)
            if "login" not in page.url:
                acc = _load()
                acc[host].update(password=pw, verified=True)  # запоминаем рабочий пароль
                ACCOUNTS.write_text(json.dumps(acc, ensure_ascii=False, indent=2), encoding="utf-8")
                log.info("Вход в кабинет %s: успешно", host)
                return True
        log.info("Вход в кабинет %s: не удался (пароль не подошёл)", host)
        return False
    except Exception as e:
        log.warning("Вход в кабинет %s упал: %s", host, e)
        return False
    finally:
        await page.close()
