"""Оркестратор: ведёт одну разведку от ссылки до бота и держит Telegram на связи.

Работает в отдельном потоке со своим asyncio-циклом — панель кладёт туда задачи.
"""
import asyncio
import json
import logging
import os
import re
import threading

from .config import DATA_DIR
from .form import CTA_TEXT, first_bot, hunt_bot, submit_form
from .investigation import Investigation
from .landing import parse_telegram, scout_landing

TELEGRAM_URL = re.compile(r"^https?://(t\.me|telegram\.me)/", re.I)
from .persona import Persona
from .telegram_agent import JOIN_URL, TelegramAgent

# Ссылки на лендинге, которые стоит сохранить: программа курса, тарифы, подробности
PROGRAM_LINK = re.compile(r"программ|тариф|подробнее|что (будет|входит)|о курсе", re.I)


def setup_logging():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(DATA_DIR / "scout.log", encoding="utf-8"), logging.StreamHandler()],
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


class Agent:
    def __init__(self):
        setup_logging()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="scout-agent").start()
        self.tg = TelegramAgent()
        self.submit(self.tg.connect())
        from .email_agent import MailAgent
        self.mail = MailAgent(self)
        self.submit(self.mail.run())
        from .storage import sync_loop
        self.submit(sync_loop())
        from .miro import refresh_loop
        self.submit(refresh_loop())  # схемы в Miro — сами раз в час, если в воронке новые касания
        from .webinar import night_loop
        self.submit(night_loop())  # расшифровки эфиров — ночью, когда ничего не пишется
        from .insights import weekly_loop
        self.submit(weekly_loop())  # анализ воронок — каждый понедельник
        if os.getenv("SCOUT_CREATIVES", "1") == "1":  # нужен Xvfb + Google Chrome (deploy/setup_server.sh)
            from .creatives import loop as creatives_loop
            self.submit(creatives_loop())  # креативы: баннеры и объявления на vc.ru, Дзене, Mail.ru — раз в 3 часа
        from .seo import weekly_loop as seo_weekly
        self.submit(seo_weekly())  # SEO: подсказки Яндекса/Google заново — каждый понедельник
        self.submit(self._resume_webinars())
        from .offers import backfill, daily_loop as banks_daily
        self.submit(backfill())  # ссылки оплаты, записанные раньше (раньше их не открывали)
        self.submit(banks_daily())  # банки: каждый день с 05:00 — новые ссылки оплаты + пересчёт + срез дня

    async def _resume_webinars(self):
        from .autowebinar import resume_all
        resume_all()  # эфиры, запланированные до перезапуска агента

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def reconnect(self):
        if self.tg.client:
            await self.tg.client.disconnect()
        self.tg = TelegramAgent()
        return await self.tg.connect()

    async def investigate(self, url: str, by: str = "", fresh_email: bool = False, owner: str = "") -> Investigation:
        if TELEGRAM_URL.search(url):
            return await self.investigate_telegram(url, by, owner)
        inv = Investigation.create(url, by, owner)
        landing = await scout_landing(url, inv)

        if not self.tg.ready:
            inv.log_event("telegram", "skip", f"Telegram не подключён ({self.tg.error}) — разведка остановлена на лендинге")
            return inv

        persona = Persona.load(inv, telegram=self.tg.me.username or "", fresh_email=fresh_email)
        if fresh_email:
            inv.log_event("form", "fresh_email", f"Агент идёт как новый клиент — почта {persona.data['email']}")
        bot, res = None, {}
        # Формы может не быть в странице: её открывает кнопка «Участвовать» (окно с виджетом GetCourse)
        if landing["forms"] or any(CTA_TEXT.search(b) for b in landing.get("buttons", [])):
            try:
                res = await submit_form(landing["final_url"], inv, persona)
                bot = res.get("telegram")
            except Exception as e:
                # Сломанная форма не должна ронять всю разведку: лендинг уже сохранён, бот может быть и так
                logging.getLogger("scout.agent").exception("Форма упала")
                inv.log_event("form", "error", f"Форму отправить не удалось: {str(e).splitlines()[0][:200]}")
        bot = bot or first_bot(landing)
        if not bot:
            # Ни форма, ни ссылки бота не дали — жмём на лендинге всё, что похоже на «в Telegram / в бота»
            try:
                bot = await hunt_bot(landing["final_url"], inv)
            except Exception:
                logging.getLogger("scout.agent").exception("Поиск бота кнопками упал")

        # Лендинг сразу с записью эфира в плеере, без регистрации (школа-D: «Эфир уже прошёл — смотрите запись»):
        # записываем её как вебинар, а «программу / тарифы» — в лид-магниты (оплату не открываем)
        from . import autowebinar
        from .magnets import is_payment
        from .webinar import VIDEO_EMBED
        if not res.get("ok") and any(VIDEO_EMBED.search(l["url"]) for l in landing.get("links", [])):
            inv.log_event("webinar", "replay_on_landing", "На лендинге сразу запись эфира — агент её записывает")
            autowebinar.schedule(inv, landing["final_url"], context=f"{landing.get('title', '')} эфир", source="лендинга")
        for l in landing.get("links", []):
            if PROGRAM_LINK.search(l.get("text", "")) and not is_payment(l["url"]):
                self.tg.collect_later(inv, l["url"], source="лендинг")
            elif is_payment(l["url"]):  # кнопка «Купить/Оплатить» тарифа — страница оплаты (офферы, банки)
                self.tg.collect_later(inv, l["url"], source=f"лендинг: «{l.get('text', '')[:40]}»")

        if bot and bot.get("username"):
            await self.tg.start_bot(inv, bot["username"], bot.get("start", ""))
        else:
            hunt = res.get("bot_hunt")
            inv.log_event("telegram", "skip",
                          ("Бота не нашёл: ни ссылок, ни перехода после заявки"
                           + (f"; нажимал «{'», «'.join(hunt)}»" if hunt else "; кнопок «в Telegram» нет")
                           + " — жду бота из письма/канала") if res.get("ok") else "Бот воронки не найден")
        return inv

    async def investigate_telegram(self, url: str, by: str = "", owner: str = "") -> Investigation:
        """Ссылка прямо в Telegram: бот — заходим в него, канал — собираем посты (без видео)."""
        if not self.tg.ready:
            raise RuntimeError(f"Telegram не подключён: {self.tg.error}")
        inv = Investigation.create(url, by, owner)
        tg = parse_telegram(url)
        if tg["start"] or tg.get("is_bot"):
            await self.tg.start_bot(inv, tg["username"], tg["start"])
            return inv
        if not JOIN_URL.match(url):
            raise RuntimeError("Это ссылка на пост, а не на канал — пришли ссылку вида t.me/канал или t.me/+приглашение")
        idx = inv.path / "magnets.json"
        idx.write_text(json.dumps([url]), encoding="utf-8")
        meta = await self.tg.collect_channel(inv, url, 1, source="ссылка из панели")
        if meta.get("kind") == "bot":  # username без «bot» в конце, но это бот
            await self.tg.start_bot(inv, tg["username"], "")
        return inv

    async def webinar(self, inv: Investigation, url: str, max_hours: float = 5, rel: str = "webinar"):
        from .webinar import attend
        return await attend(inv, url, max_hours, rel)

    async def resume_bot(self, inv: Investigation):
        """Запустить бота в уже существующей разведке — по личной ссылке, полученной после формы."""
        if not self.tg.ready:
            raise RuntimeError(f"Telegram не подключён: {self.tg.error}")
        sub = inv.path / "form" / "submit.json"
        bot = json.loads(sub.read_text(encoding="utf-8")).get("telegram") if sub.exists() else None
        if not bot:
            links = json.loads((inv.path / "landing" / "links.json").read_text(encoding="utf-8"))
            bot = first_bot(links)
        if not bot:
            raise RuntimeError("В этой разведке нет ссылки на бота")
        await self.tg.start_bot(inv, bot["username"], bot.get("start", ""))
