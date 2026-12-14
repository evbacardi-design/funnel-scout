"""Модуль Telegram: агент от своего аккаунта проходит бота воронки и записывает всё.

- /start с меткой из ссылки воронки
- каждое сообщение бота (текст, кнопки, медиа) → telegram/messages.jsonl
- кнопки жмёт сам: одна кнопка — жмёт её, развилка — случайный выбор (пишется в persona.json)
- просит подписаться на канал — подписывается
- спрашивает имя/почту/телефон текстом — отвечает
- слушает дожимы, пока работает панель; при запуске догружает пропущенное
"""
import asyncio
import json
import logging
import os
import random
import re
from datetime import datetime, timedelta, timezone
from getpass import getpass
from pathlib import Path

from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import UserAlreadyParticipantError

from .config import (CHANNEL_MAX_FILE, CHANNEL_VIDEO, INVESTIGATIONS_DIR, PERSONA_PHONE, TELEGRAM_API_HASH,
                     TELEGRAM_API_ID, TELEGRAM_DIR, telegram_configured)
from .investigation import Investigation
from .landing import classify, parse_telegram
from . import autowebinar
from .autowebinar import is_webinar_link
from .magnets import collect, is_magnet, is_payment

MAX_MAGNETS = 25  # на одну разведку — боты с длинной историей иначе забивают очередь
SHORTENER = re.compile(r"//(gcsd\.ru|clck\.ru|bit\.ly|tinyurl\.com|vk\.cc|goo\.su|cutt\.ly|t\.ly|is\.gd|u\.to|"
                       r"rebrand\.ly|shorturl\.at|surl\.li|tg\.pulse\.is)/", re.I)
GC_AUTH = re.compile(r"/pl/telegram/auth\?", re.I)  # ссылка «авторизоваться» из бота GetCourse
from .persona import Persona

log = logging.getLogger("scout.telegram")

SESSION = TELEGRAM_DIR / "agent"  # → agent.session
TRACKED = TELEGRAM_DIR / "tracked.json"  # id бота → папка расследования
def _foreign(msg) -> bool:
    """Пост переслан из чужого канала (гостевая колонка автора у Т-Бизнеса с «Подписаться на Т-Бизнес секреты»):
    его ссылки ведут не в воронку — не собираем (школа-P/школа-O)."""
    fwd = getattr(msg, "fwd_from", None)
    if not fwd:
        return False
    return fwd.from_id is None or utils.get_peer_id(fwd.from_id) != msg.chat_id


CHANNELS = TELEGRAM_DIR / "channels.json"  # каналы воронок, за новыми постами которых следим

MAX_ACTIONS = 40  # предохранитель от зацикливания в одном боте
STOP_WORDS = re.compile(r"отпис|\bстоп\b|stop|unsubscribe|отказ|не интерес|удалить|жалоб", re.I)
CONFIRM_SUB = re.compile(r"провер|подписал|готово|я в канале|сделал|вступил", re.I)
ASKS_INPUT = re.compile(r"\?|напиш|введи|укажи|отправ|пришли", re.I)
WEBINAR_URL = re.compile(r"bizon365|getcourse|/webinar|/room|/pl/webinar", re.I)
JOIN_URL = re.compile(r"https?://(?:t\.me|telegram\.me)/(?:s/)?(\+|joinchat/)?([\w-]+)/?$", re.I)
POST_URL = re.compile(r"https?://(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z]\w{3,})/(\d+)/?(?:\?.*)?$", re.I)

BUTTON_KINDS = {
    types.ButtonTypeDefault: "reply",
    types.InlineButtonTypeCallback: "callback",
    types.InlineButtonTypeUrl: "url",
    types.InlineButtonTypeUrlAuth: "url",
    types.ButtonTypeRequestPhone: "phone",
    types.InlineButtonTypeWebView: "webapp",
    types.ButtonTypeSimpleWebView: "webapp",
}
ACTIONABLE = {"reply", "callback", "phone"}


def make_client() -> TelegramClient:
    TELEGRAM_DIR.mkdir(parents=True, exist_ok=True)
    # Свои ключи приложения с my.telegram.org — агент представляется своим приложением
    return TelegramClient(str(SESSION), int(TELEGRAM_API_ID), TELEGRAM_API_HASH,
                          device_model=os.getenv("TELEGRAM_DEVICE_MODEL", "Scout PC"),
                          system_version="Windows 10", app_version="1.0",
                          lang_code="ru", system_lang_code="ru-RU")


def _post_stats(msg) -> dict:
    """Просмотры, пересылки и сумма реакций поста канала."""
    reactions = 0
    try:
        reactions = sum(r.count for r in (msg.reactions.results if msg.reactions else []))
    except Exception:
        pass
    return {"views": msg.views or 0, "forwards": msg.forwards or 0, "reactions": reactions}


def _iso(dt: datetime | None = None) -> str:
    return (dt.astimezone() if dt else datetime.now().astimezone()).isoformat(timespec="seconds")


def _kind(button) -> str:
    return BUTTON_KINDS.get(type(button.type), "other")


def _url(button) -> str | None:
    return getattr(button.type, "url", None)


def track_dir(inv: Investigation) -> Path:
    return inv.dir("telegram")


class _Skip(Exception):
    """Не ошибка — просто нечего собирать."""


class Track:
    """Переписка с одним ботом внутри одного расследования."""

    def __init__(self, inv: Investigation):
        self.inv = inv
        self.dir = inv.dir("telegram")
        self.media = inv.dir("telegram/media")
        self.state_path = self.dir / "state.json"
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}
        self.state.setdefault("acted", [])
        self.state.setdefault("clicked", {})
        self.state.setdefault("actions", 0)
        # Раньше список собранных ссылок жил в state.json — переносим в общий magnets.json разведки
        idx = inv.path / "magnets.json"
        if self.state.get("magnets") and not idx.exists():
            idx.write_text(json.dumps(self.state.pop("magnets"), ensure_ascii=False, indent=2), encoding="utf-8")
        self.seen = set()
        msgs = self.dir / "messages.jsonl"
        if msgs.exists():
            for line in msgs.read_text(encoding="utf-8").splitlines():
                if k := json.loads(line).get("key"):
                    self.seen.add(k)

    @property
    def bot(self) -> str:
        return self.state["bot_username"]

    def save(self):
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def append(self, item: dict):
        if item.get("key"):
            self.seen.add(item["key"])
        with open(self.dir / "messages.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")


class TelegramAgent:
    def __init__(self):
        self.client: TelegramClient | None = None
        self.me = None
        self.error = ""
        self.tracks: dict[int, Track] = {}
        self._pending: dict[int, asyncio.Task] = {}
        self._magnet_lock = asyncio.Semaphore(2)  # не больше двух браузеров одновременно
        self._tasks: set[asyncio.Task] = set()
        self._bound: set[str] = set()  # разведки, где Telegram уже привязан к кабинету школы
        self._bot_tried: set[str] = set()
        self._resolved: set[str] = set()  # раскрытые сокращённые ссылки
        self.channels: dict[int, tuple[str, str]] = {}  # id канала → (папка разведки, папка канала в ней)

    @property
    def ready(self) -> bool:
        return self.me is not None

    def status(self) -> dict:
        return {
            "ready": self.ready,
            "connected": bool(self.client and self.client.is_connected()),
            "username": getattr(self.me, "username", None),
            "name": " ".join(filter(None, [getattr(self.me, "first_name", ""), getattr(self.me, "last_name", "")])),
            "error": self.error,
            "tracked": len(self.tracks),
        }

    # ---------- Подключение ----------
    async def ensure_connected(self):
        """Соединение может оборваться (сон ПК, смена сети, VPN) — поднимаем заново."""
        for attempt in range(3):
            if self.client.is_connected():
                return
            log.warning("Telegram отключён, переподключаюсь (попытка %s)", attempt + 1)
            try:
                await self.client.connect()
            except Exception as e:
                log.warning("Не удалось переподключиться: %s", e)
                await asyncio.sleep(3)
        if not self.client.is_connected():
            raise ConnectionError("Нет связи с Telegram — проверь интернет/VPN")

    async def connect(self) -> bool:
        if not telegram_configured():
            self.error = "Не заполнены TELEGRAM_API_ID и TELEGRAM_API_HASH в .env"
            return False
        if not SESSION.with_suffix(".session").exists():
            self.error = "Нужен вход: запусти «Вход в Telegram.bat»"
            return False
        try:
            self.client = make_client()
            await self.client.connect()
            if not await self.client.is_user_authorized():
                log.warning("Сессия Telegram не авторизована (отозвана или вход не завершён)")
                self.error = "Сессия недействительна: запусти «Вход в Telegram.bat»"
                return False
            self.me = await self.client.get_me()
        except Exception as e:
            log.exception("Ошибка подключения к Telegram")
            self.error = f"Не удалось подключиться: {e}"
            return False
        log.info("Telegram подключён: @%s", self.me.username)
        self.error = ""
        self.client.add_event_handler(self._on_message, events.NewMessage(incoming=True))
        self.client.add_event_handler(self._on_message, events.MessageEdited(incoming=True))
        self.client.add_event_handler(self._on_channel_post, events.NewMessage(func=lambda e: e.is_channel and not e.is_group))
        if CHANNELS.exists():
            self.channels = {int(k): tuple(v) for k, v in json.loads(CHANNELS.read_text(encoding="utf-8")).items()}
        await self._register_existing_channels()
        await self._load_tracked()
        task = asyncio.create_task(self._stats_loop())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    # ---------- Просмотры и реакции постов каналов (SEO: «что заходит», seo_mine) ----------
    async def _stats_loop(self):
        await asyncio.sleep(180)  # после запуска сначала боты и комнаты эфиров
        while True:
            try:
                await self.refresh_post_stats()
            except Exception:
                log.exception("Просмотры постов не обновились")
            await asyncio.sleep(7 * 24 * 3600)

    async def refresh_post_stats(self):
        """Просмотры, пересылки и реакции всех сохранённых постов → magnets/NN_tg-…/stats.json (посты собирались без них)."""
        for meta_p in INVESTIGATIONS_DIR.glob("*/magnets/*tg-*/meta.json"):
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                posts_p = meta_p.parent / "posts.jsonl"
                if not meta.get("chat_id") or not posts_p.exists():
                    continue
                ids = sorted({json.loads(l)["id"] for l in posts_p.read_text(encoding="utf-8").splitlines() if l.strip()})
                stats = {}
                for i in range(0, len(ids), 100):
                    for m in await self.client.get_messages(meta["chat_id"], ids=ids[i:i + 100]):
                        if m:
                            stats[str(m.id)] = _post_stats(m)
                    await asyncio.sleep(2)
                (meta_p.parent / "stats.json").write_text(json.dumps({"at": _iso(), "posts": stats}, ensure_ascii=False),
                                                          encoding="utf-8")
                log.info("Просмотры постов: %s — %d", meta.get("title"), len(stats))
            except Exception as e:
                log.warning("Просмотры постов %s: %s", meta_p.parent.name, e)
            await asyncio.sleep(5)

    async def _load_tracked(self):
        tracked = json.loads(TRACKED.read_text(encoding="utf-8")) if TRACKED.exists() else {}
        for bot_id, name in tracked.items():
            d = INVESTIGATIONS_DIR / name
            if d.is_dir():
                self.tracks[int(bot_id)] = Track(Investigation(d))
        # Догружаем то, что бот прислал, пока панель была выключена
        for track in self.tracks.values():
            try:
                history = await self.client.get_messages(track.bot, limit=100)
                for msg in reversed(history):
                    await self._record(track, msg)
                self._schedule(track)
                self._collect_missing(track)
            except Exception as e:
                track.inv.log_event("telegram", "error", f"Не удалось догрузить переписку: {e}")

    def _save_tracked(self):
        TRACKED.write_text(json.dumps({str(k): t.inv.path.name for k, t in self.tracks.items()},
                                      ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- Запуск бота ----------
    async def start_bot(self, inv: Investigation, username: str, start_param: str = ""):
        await self.ensure_connected()
        log.info("Запускаю бота @%s start=%s для %s", username, start_param, inv.path.name)
        entity = await self.client.get_entity(username)
        track = Track(inv)
        track.state.update(bot_id=entity.id, bot_username=entity.username or username,
                           start_param=start_param, started_at=_iso())
        track.save()
        self.tracks[entity.id] = track
        self._save_tracked()

        await asyncio.sleep(random.uniform(2, 5))
        if start_param:
            await self.client(functions.messages.StartBotRequest(bot=entity, peer=entity, start_param=start_param))
        else:
            await self.client.send_message(entity, "/start")
        for msg in await self.client.get_messages(entity, limit=1):
            await self._record(track, msg)
        inv.log_event("telegram", "start", f"Агент запустил бота @{track.bot}"
                      + (f" с меткой {start_param}" if start_param else ""))

    # ---------- Запись сообщений ----------
    async def _on_message(self, event):
        if not event.is_private or event.chat_id not in self.tracks:
            return
        track = self.tracks[event.chat_id]
        if await self._record(track, event.message):
            self._schedule(track)

    async def _record(self, track: Track, msg) -> dict | None:
        key = f"{msg.id}:{int(msg.edit_date.timestamp()) if msg.edit_date else 0}"
        if key in track.seen:
            return None
        buttons = []
        for row in (await msg.get_buttons() or []) if not msg.out else []:
            buttons.append([{"text": b.text, "kind": _kind(b.button), "url": _url(b.button)} for b in row])
        links = [ent.url if isinstance(ent, types.MessageEntityTextUrl) else txt
                 for ent, txt in msg.get_entities_text()
                 if isinstance(ent, (types.MessageEntityTextUrl, types.MessageEntityUrl))]
        links += [b["url"] for row in buttons for b in row if b["url"]]
        item = {
            "key": key, "id": msg.id, "ts": _iso(msg.edit_date or msg.date),
            "from": "agent" if msg.out else "bot", "text": msg.message or "",
            "edited": bool(msg.edit_date), "buttons": buttons, "links": links,
            "media": await self._save_media(track, msg),
        }
        track.append(item)

        if item["from"] == "bot":
            what = item["text"].strip().replace("\n", " ")[:90] or (item["media"] or {}).get("kind", "сообщение")
            track.inv.log_event("telegram", "edit" if item["edited"] else "message",
                                f"Бот: {what}", files=[item["media"]["file"]] if (item["media"] or {}).get("file") else [])
            # Ссылки вместе с подписью (текст кнопки или ссылки): по подписи понятно, вход ли это на эфир
            labeled = [(e.url, t) if isinstance(e, types.MessageEntityTextUrl) else (t, "")
                       for e, t in msg.get_entities_text()
                       if isinstance(e, (types.MessageEntityTextUrl, types.MessageEntityUrl))]
            labeled += [(b["url"], b["text"]) for row in buttons for b in row if b["url"]]
            for u, label in labeled:
                if is_webinar_link(u, label, item["text"]):
                    autowebinar.schedule(track.inv, u, context=f"{item['text']} {label}",
                                         source=f"бота @{track.bot}", sent_at=msg.date)
                    continue  # комнату эфира не собираем как лид-магнит — туда придёт агент-зритель
                self.collect_later(track.inv, u, source=f"@{track.bot}")
        return item

    # ---------- Лид-магниты ----------
    def collect_later(self, inv: Investigation, url: str, source: str = "") -> bool:
        """Поставить ссылку в сбор (один раз на разведку). Каналы — через Telegram, остальное — браузером."""
        # Сокращённая ссылка (gcsd.ru, clck.ru, bit.ly…) — сначала узнаём, куда ведёт: часто это канал или бот
        if SHORTENER.search(url or "") and url not in self._resolved:
            self._resolved.add(url)

            async def expand():
                from .email_agent import _resolve
                final = await asyncio.to_thread(_resolve, url)
                self.collect_later(inv, final, source)  # url уже в _resolved — второй раз сюда не зайдём
            task = asyncio.create_task(expand())
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return False
        # t.me/канал?clarity_uid=… — метки отслеживания мешают узнать канал; у ботов параметр start оставляем
        if classify(url or "", "") == "telegram" and "?" in url and "start=" not in url:
            url = url.split("?")[0]
        # Ссылка на бота (в посте канала, на странице…) — если в этой воронке агент ещё ни в одного бота
        # не зашёл, идём туда: часто именно бот — следующий шаг воронки
        if classify(url or "", "") == "telegram":
            tg = parse_telegram(url)
            if tg.get("username") and not tg["username"].startswith("+") and (tg.get("is_bot") or tg.get("start")):
                if self.ready and not (inv.path / "telegram" / "state.json").exists() and url not in self._bot_tried:
                    self._bot_tried.add(url)
                    inv.log_event("telegram", "bot_link", f"Найдена ссылка на бота @{tg['username']} ({source}) — агент идёт в бота")
                    task = asyncio.create_task(self.start_bot(inv, tg["username"], tg.get("start", "")))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                return False
        idx = inv.path / "magnets.json"
        done = json.loads(idx.read_text(encoding="utf-8")) if idx.exists() else []
        is_channel = bool(JOIN_URL.match(url or ""))
        if not (is_magnet(url) or is_channel) or url in done:
            return False
        if is_payment(url):
            offers = inv.path / "offers.json"
            seen = json.loads(offers.read_text(encoding="utf-8")) if offers.exists() else []
            if url not in [o["url"] for o in seen]:
                seen.append({"url": url, "source": source, "ts": _iso()})
                offers.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
                inv.log_event("offer", "payment_link", f"Ссылка на оплату/заказ: {url[:120]}", url=url)
            # Неоплаченный заказ на агента допустим (хозяин,) — открываем страницу оплаты: цены, рассрочка,
            # банки. Ничего не нажимаем и не платим (offers.collect)
            from . import offers as offers_mod
            if offers_mod.wanted(inv, url):
                task = asyncio.create_task(offers_mod.collect(inv, url, source))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return False
        if len(done) >= MAX_MAGNETS:
            return False
        done.append(url)
        idx.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        coro = self.collect_channel if is_channel else self._collect
        if GC_AUTH.search(url):
            coro = self._bind_account  # «авторизуйтесь в боте» — открыть ссылку можно только залогиненным
        task = asyncio.create_task(coro(inv, url, len(done), source))
        self._tasks.add(task)  # держим ссылку, иначе задачу может съесть сборщик мусора
        task.add_done_callback(self._tasks.discard)
        return True

    async def collect_channel(self, inv: Investigation, url: str, n: int, source: str = "",
                              limit: int = 50, link_budget: int = 15, from_id: int = 0) -> dict:
        """Telegram-канал: вступаем и сохраняем посты — текст, фото, файлы, ссылки. Видео по умолчанию не качаем.
        from_id — прогрев в основном канале автора: все посты начиная с этого (t.me/канал/18067), без отсечки по неделе."""
        m = JOIN_URL.match(url)
        rel = f"magnets/{n:02d}_tg-{re.sub(r'[^A-Za-z0-9_-]', '', m.group(2))[:30]}"
        out = inv.dir(rel)
        meta = {"url": url, "final_url": url, "title": "", "kind": "telegram", "source": source, "files": [],
                "skipped": 0}
        try:
            await self.ensure_connected()
            if m.group(1):  # приглашение t.me/+hash
                try:
                    await self.client(functions.messages.ImportChatInviteRequest(m.group(2)))
                except UserAlreadyParticipantError:
                    pass
                # Формат ответа на вступление меняется между версиями Telegram — канал берём проверкой приглашения
                chat = (await self.client(functions.messages.CheckChatInviteRequest(m.group(2)))).chat
            else:
                chat = await self.client.get_entity(m.group(2))
                if isinstance(chat, types.User):
                    meta.update(kind="bot", title=f"@{chat.username}",
                                error="Ссылка ведёт в другого бота — пока не заходим")
                    raise _Skip
                await self.client(functions.channels.JoinChannelRequest(chat))
            meta["title"] = getattr(chat, "title", "")
            meta["chat_id"] = utils.get_peer_id(chat)
            # Один канал часто дают разными ссылками (открытая + приглашения) — собираем его один раз
            for other in inv.path.glob("magnets/*/meta.json"):
                if other.parent != out and json.loads(other.read_text(encoding="utf-8")).get("chat_id") == meta["chat_id"]:
                    import shutil
                    shutil.rmtree(out, ignore_errors=True)
                    log.info("Канал «%s» уже собран в этой разведке (%s) — дубль не создаю", meta["title"], other.parent.name)
                    return {**meta, "duplicate_of": other.parent.name}
            inv.log_event("telegram", "subscribe", f"Агент вступил в канал «{meta['title']}»")

            posts, lines = [], []
            if from_id:
                meta["from_id"] = from_id
                history = await self.client.get_messages(chat, limit=500, min_id=from_id - 1)
            else:
                history = await self.client.get_messages(chat, limit=limit)
            # Канал под запуск (виден его первый пост) — весь; основной канал автора — только последние 7 дней:
            # старые посты к запуску не относятся (школа-T,)
            if history and not from_id and min(m.id for m in history) > 5:
                week = datetime.now(timezone.utc) - timedelta(days=7)
                history = [m for m in history if m.date and m.date >= week]
            for msg in reversed(history):
                post, line = await self._channel_post(inv, out, msg, meta)
                posts.append(post)
                lines.append(line)
                for u in ([] if _foreign(msg) else post["links"]):  # ссылки внутри поста — тоже лид-магниты (таблица, PDF…)
                    if link_budget > 0 and self.collect_later(inv, u, source=meta["title"]):
                        link_budget -= 1
            (out / "posts.jsonl").write_text("\n".join(json.dumps(p, ensure_ascii=False) for p in posts), encoding="utf-8")
            (out / "posts.txt").write_text(f"{meta['title']}\n{url}\n\n" + "\n\n".join(lines), encoding="utf-8")
            meta["files"].insert(0, f"{rel}/posts.txt")
            meta["posts"] = len(posts)
            self._watch_channel(utils.get_peer_id(chat), inv, rel)
        except _Skip:
            pass
        except Exception as e:
            log.exception("Не удалось собрать канал %s", url)
            meta["error"] = ("Канал по заявке — агент подал заявку, ждём одобрения"
                             if "INVITE_REQUEST_SENT" in str(e) else str(e))
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if not meta.get("error"):
            skipped = f", видео пропущено: {meta['skipped']}" if meta["skipped"] else ""
            inv.log_event("magnet", "telegram", f"Собран канал «{meta['title']}»: {meta.get('posts', 0)} постов{skipped}",
                          files=meta["files"], url=url)
        else:
            inv.log_event("magnet", "error", f"Канал {url}: {meta['error']}")
        return meta

    async def _bind_account(self, inv: Investigation, url: str, n: int, source: str = ""):
        """Бот GetCourse: «Чтобы использовать бота, авторизуйтесь». Ссылка привязывает Telegram к аккаунту
        ученика — открываем её, войдя в кабинет. Логин/пароль приходят письмом «Добро пожаловать»: ждём до 30 мин."""
        from .accounts import get
        for _ in range(30):
            if get(url):
                break
            await asyncio.sleep(60)
        else:
            inv.log_event("telegram", "error", "Бот просит авторизоваться, но письма с доступом к кабинету нет — "
                                               "привязать Telegram не удалось")
            return
        # Бот присылает «авторизуйтесь» на каждый /start — привязываем один раз на разведку
        if inv.path.name in self._bound:
            return
        self._bound.add(inv.path.name)
        inv.log_event("telegram", "bind", "Бот просит авторизоваться — вхожу в кабинет школы и привязываю Telegram")
        from playwright.async_api import async_playwright

        from .accounts import ensure_login
        from .config import HEADLESS
        state = inv.path / "browser_state.json"
        async with self._magnet_lock:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=HEADLESS)
                ctx = await browser.new_context(locale="ru-RU", storage_state=str(state) if state.exists() else None)
                try:
                    await ensure_login(ctx, url)
                    page = await ctx.new_page()
                    await page.goto(url, wait_until="domcontentloaded", timeout=40_000)
                    await page.wait_for_timeout(2000)
                    # «Вы подтверждаете подключение к Telegram?» → «Да, подтверждаю»
                    btn = page.locator("button:visible, a.btn:visible, input[type=submit]:visible").filter(
                        has_text=re.compile(r"подтвержда|подключ|да\b|продолж", re.I)).first
                    if await btn.count():
                        await btn.click()
                        await page.wait_for_timeout(4000)
                    await page.screenshot(path=str(track_dir(inv) / "bind.png"))
                    text = (await page.evaluate("document.body.innerText"))[:300].replace("\n", " ")
                    await ctx.storage_state(path=str(state))
                    inv.log_event("telegram", "bound", f"Привязка Telegram к кабинету школы: {text[:160]}",
                                  files=["telegram/bind.png"])
                    bound = True
                except Exception as e:
                    log.exception("Привязка Telegram не удалась")
                    inv.log_event("telegram", "error", f"Привязка Telegram не удалась: {e}")
                    bound = False
                finally:
                    await browser.close()
        # Аккаунт привязан — нажимаем /start ещё раз (как человек): теперь бот запускает воронку
        track = next((t for t in self.tracks.values() if t.inv.path == inv.path), None)
        if bound and track:
            await asyncio.sleep(random.uniform(3, 8))
            await self.ensure_connected()
            entity = await self.client.get_input_entity(track.bot)
            param = track.state.get("start_param", "")
            if param:
                await self.client(functions.messages.StartBotRequest(bot=entity, peer=entity, start_param=param))
            else:
                await self.client.send_message(entity, "/start")
            for msg in await self.client.get_messages(entity, limit=1):
                await self._record(track, msg)
            inv.log_event("telegram", "restart", f"После привязки агент снова нажал /start в @{track.bot}")

    async def _channel_post(self, inv: Investigation, out: Path, msg, meta: dict) -> tuple[dict, str]:
        """Один пост канала → запись для ленты (текст, медиа без тяжёлого видео, ссылки вместе с кнопками)."""
        media, note = None, ""
        if msg.media and not isinstance(msg.media, types.MessageMediaWebPage):
            size = msg.file.size if msg.file and msg.file.size else 0
            heavy = (msg.video or msg.video_note or msg.gif) and not CHANNEL_VIDEO
            if heavy or size > CHANNEL_MAX_FILE:
                kind = "кружок" if msg.video_note else "видео" if (msg.video or msg.gif) else "файл"
                note = f"[{kind} {size / 2**20:.0f} МБ — не скачано]"
                meta["skipped"] = meta.get("skipped", 0) + 1
            else:
                try:
                    # CDN-файлы иногда не падают, а висят — больше 90 секунд на файл не ждём
                    path = await asyncio.wait_for(msg.download_media(file=str(out)), timeout=90)
                except Exception as e:
                    # Файлы популярных каналов Telegram отдаёт через CDN, а Telethon его не тянет —
                    # пропускаем один файл, канал собираем дальше
                    log.warning("Файл из канала не скачался: %s", e)
                    path, note = None, "[файл не скачался — Telegram отдаёт его через CDN]"
                    meta["skipped"] = meta.get("skipped", 0) + 1
                if path:
                    media = Path(path).resolve().relative_to(inv.path.resolve()).as_posix()
                    note = f"[файл: {Path(media).name}]"
                    if not msg.photo:  # документы (PDF, таблицы…) — главное в лид-магните
                        meta.setdefault("files", []).append(media)
        labeled = [(e.url, t) if isinstance(e, types.MessageEntityTextUrl) else (t, "")
                   for e, t in msg.get_entities_text()
                   if isinstance(e, (types.MessageEntityTextUrl, types.MessageEntityUrl))]
        try:  # кнопки под постом («Перейти на эфир», «Забрать гайд»)
            for row in await msg.get_buttons() or []:
                for b in row:
                    if _url(b.button):
                        labeled.append((_url(b.button), b.text))
        except Exception:
            pass
        links = [u for u, _ in labeled]
        post = {"id": msg.id, "ts": _iso(msg.date), "text": msg.message or "", "media": media, "note": note,
                "links": links, "labels": [l for _, l in labeled], **_post_stats(msg)}
        line = (f"--- {_iso(msg.date)} ---\n{msg.message or ''}" + (f"\n{note}" if note else "")
                + "".join(f"\n→ {u}" for u in links))
        # Ссылка на эфир в посте канала — в автозапись (школы часто кидают вход на эфир именно в канал)
        for u, label in labeled:
            if is_webinar_link(u, label, msg.message or ""):
                autowebinar.schedule(inv, u, context=f"{msg.message or ''} {label}",
                                     source=f"канала «{meta.get('title', '')}»", sent_at=msg.date)
        return post, line

    async def _register_existing_channels(self):
        """Каналы, собранные до появления слежки, — тоже следим за новыми постами."""
        known = {(n, r) for n, r in self.channels.values()}
        for meta_p in INVESTIGATIONS_DIR.glob("*/magnets/*tg-*/meta.json"):
            inv_name, rel = meta_p.parts[-4], f"magnets/{meta_p.parts[-2]}"
            if (inv_name, rel) in known:
                continue
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
                m = JOIN_URL.match(meta.get("url", ""))
                if meta.get("error") or not m:
                    continue
                if m.group(1):
                    chat = (await self.client(functions.messages.CheckChatInviteRequest(m.group(2)))).chat
                else:
                    chat = await self.client.get_entity(m.group(2))
                self._watch_channel(utils.get_peer_id(chat), Investigation(INVESTIGATIONS_DIR / inv_name), rel)
                log.info("Слежу за каналом «%s» (%s)", meta.get("title"), inv_name)
            except Exception as e:
                log.warning("Не удалось поставить на слежку канал %s: %s", meta_p, e)

    # ---------- Слежка за каналами воронки (новые посты) ----------
    def _watch_channel(self, chat_id: int, inv: Investigation, rel: str):
        self.channels[chat_id] = (inv.path.name, rel)
        CHANNELS.write_text(json.dumps({str(k): v for k, v in self.channels.items()}, ensure_ascii=False, indent=2),
                            encoding="utf-8")

    async def _on_channel_post(self, event):
        if event.chat_id not in self.channels:
            return
        name, rel = self.channels[event.chat_id]
        d = INVESTIGATIONS_DIR / name
        if not d.is_dir():
            return
        inv, out = Investigation(d), d / rel
        meta_p = out / "meta.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {"title": "", "skipped": 0}
        post, line = await self._channel_post(inv, out, event.message, meta)
        with open(out / "posts.jsonl", "a", encoding="utf-8") as f:
            f.write("\n" + json.dumps(post, ensure_ascii=False))
        with open(out / "posts.txt", "a", encoding="utf-8") as f:
            f.write("\n\n" + line)
        meta["posts"] = meta.get("posts", 0) + 1
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        what = (post["text"].strip().replace("\n", " ")[:90]) or post["note"] or "пост"
        inv.log_event("telegram", "channel_post", f"Канал «{meta.get('title', '')}»: {what}")
        for u in ([] if _foreign(event.message) else post["links"]):
            self.collect_later(inv, u, source=meta.get("title", ""))

    async def _collect(self, inv: Investigation, url: str, n: int, source: str = ""):
        async with self._magnet_lock:
            try:
                log.info("Собираю лид-магнит %s", url)
                await collect(url, inv, n, source=source)
            except Exception as e:
                log.exception("Не удалось собрать %s", url)
                inv.log_event("magnet", "error", f"Не удалось открыть {url}: {e}")

    def _collect_missing(self, track: Track):
        """Ссылки из сообщений, пришедших до появления этой функции или пока панель была закрыта."""
        msgs = track.dir / "messages.jsonl"
        if not msgs.exists():
            return
        for line in msgs.read_text(encoding="utf-8").splitlines():
            m = json.loads(line)
            if m.get("from") == "bot":
                for u in m.get("links", []):
                    self.collect_later(track.inv, u, source=f"@{track.bot}")

    async def _save_media(self, track: Track, msg) -> dict | None:
        if not msg.media or isinstance(msg.media, types.MessageMediaWebPage):
            return None
        kind = ("video_note" if msg.video_note else "voice" if msg.voice else "sticker" if msg.sticker
                else "photo" if msg.photo else "video" if msg.video else "audio" if msg.audio
                else "document" if msg.document else "other")
        if kind == "other":
            return {"kind": kind}
        try:
            path = await asyncio.wait_for(msg.download_media(file=str(track.media)), timeout=120)
            return {"kind": kind, "file": Path(path).resolve().relative_to(track.inv.path.resolve()).as_posix()}
        except Exception as e:
            return {"kind": kind, "error": str(e)}

    # ---------- Действия ----------
    def _schedule(self, track: Track):
        """Ждём паузу как человек; если бот шлёт серию сообщений — действуем после последнего."""
        bot_id = track.state["bot_id"]
        if (t := self._pending.get(bot_id)) and not t.done():
            t.cancel()
        self._pending[bot_id] = asyncio.create_task(self._act_later(track))

    async def _act_later(self, track: Track):
        await asyncio.sleep(random.uniform(5, 12))
        try:
            await self.ensure_connected()
            await self._act(track)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Ошибка при действии в боте @%s", track.bot)
            track.inv.log_event("telegram", "error", f"Ошибка при действии в боте: {e}")

    async def _act(self, track: Track):
        st = track.state
        if st["actions"] >= MAX_ACTIONS:
            return
        recent = []
        for msg in await self.client.get_messages(track.bot, limit=10):
            if msg.out:
                break  # всё, что раньше нашего последнего ответа, уже отработано
            recent.append(msg)
        if not recent:
            return

        target = None
        for msg in recent:  # от новых к старым
            rows = await msg.get_buttons() or []
            if any(_kind(b.button) in ACTIONABLE for row in rows for b in row):
                target = msg
                break

        if target is None:
            await self._answer_text(track, recent[0])
            return

        akey = f"{target.id}:{int(target.edit_date.timestamp()) if target.edit_date else 0}"
        if akey in st["acted"]:
            return
        persona = Persona.load(track.inv)
        flat = [b for row in await target.get_buttons() for b in row]
        text = target.message or ""

        # Просят подписаться — подписываемся на каналы из кнопок
        if re.search(r"подпиш", text, re.I):
            for b in flat:
                if _kind(b.button) == "url":
                    await self._join(track, _url(b.button))

        options = [b for b in flat if _kind(b.button) in ACTIONABLE and not STOP_WORDS.search(b.text)
                   and st["clicked"].get(b.text, 0) < 2]
        if not options:
            return
        confirm = [b for b in options if CONFIRM_SUB.search(b.text)]
        fresh = [b for b in options if b.text not in st["clicked"]] or options
        if confirm:
            choice = confirm[0]
        elif len(fresh) == 1:
            choice = fresh[0]
        else:
            answer = persona.pick("bot", text, [b.text for b in fresh])
            choice = next(b for b in fresh if b.text == answer)

        kind = _kind(choice.button)
        res = await choice.click(share_phone=True) if kind == "phone" else await choice.click()
        st["acted"].append(akey)
        st["clicked"][choice.text] = st["clicked"].get(choice.text, 0) + 1
        st["actions"] += 1
        track.save()

        if isinstance(res, types.Message) or hasattr(res, "out"):
            await self._record(track, res)  # кнопка обычной клавиатуры = наше сообщение
        else:
            track.append({"key": None, "id": None, "ts": _iso(), "from": "agent", "action": "click",
                          "text": choice.text, "answer": getattr(res, "message", None)})
        track.inv.log_event("telegram", "click", f"Агент нажал «{choice.text}»")

    async def _answer_text(self, track: Track, msg):
        """Бот спрашивает текстом (без кнопок) — отвечаем, если это имя/почта/телефон."""
        text = msg.message or ""
        akey = f"{msg.id}:text"
        if not ASKS_INPUT.search(text) or akey in track.state["acted"]:
            return
        # Вопрос — это короткое сообщение со знаком вопроса. «Меня зовут Татьяна…» в длинном рассказе — не вопрос
        if len(text) > 400 or "?" not in text:
            return
        p = Persona.load(track.inv)
        answer = None
        if re.search(r"e-?mail|почт", text, re.I):
            answer = p.data["email"]
        elif re.search(r"телефон|номер", text, re.I):
            answer = p.data["phone"]
        elif re.search(r"имя|зовут|как к (вам|тебе)", text, re.I):
            answer = p.first_name
        if not answer:
            return
        track.state["acted"].append(akey)
        track.state["actions"] += 1
        track.save()
        sent = await self.client.send_message(track.bot, answer)
        await self._record(track, sent)
        track.inv.log_event("telegram", "reply", f"Агент ответил: {answer}")

    async def _join(self, track: Track, url: str | None):
        m = JOIN_URL.match(url or "")
        if not m:
            return
        try:
            if m.group(1):
                await self.client(functions.messages.ImportChatInviteRequest(m.group(2)))
            else:
                ent = await self.client.get_entity(m.group(2))
                if isinstance(ent, types.User):
                    return  # это бот или человек, а не канал
                await self.client(functions.channels.JoinChannelRequest(ent))
            track.inv.log_event("telegram", "subscribe", f"Агент подписался: {url}")
        except UserAlreadyParticipantError:
            pass
        except Exception as e:
            track.inv.log_event("telegram", "error", f"Не удалось подписаться на {url}: {e}")


async def login():
    """Первый вход: код придёт в Telegram на телефоне агента."""
    if not telegram_configured():
        print("Сначала заполни TELEGRAM_API_ID и TELEGRAM_API_HASH в файле .env")
        return
    import socket
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", 8765)) == 0:
            print("Панель Разведчика запущена — закрой её окно и запусти вход снова.")
            return
    client = make_client()
    await client.start(
        phone=lambda: PERSONA_PHONE or input("Номер телефона агента (+7…): "),
        code_callback=lambda: input("Код из Telegram: "),
        password=lambda: getpass("Облачный пароль (ввод скрыт): "),
    )
    me = await client.get_me()
    print(f"\nГотово! Агент вошёл как {me.first_name} (@{me.username or 'без username'})")
    if not me.username:
        print("Совет: задай агенту username в настройках Telegram — его просят в формах.")
    await client.disconnect()
