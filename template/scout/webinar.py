"""Модуль «Вебинар»: агент заходит на эфир как зритель и записывает его.

1. Если по ссылке форма входа (чекин) — заполняет её данными агента и идёт в комнату.
2. Сидит в комнате в настоящем Chrome (у встроенного Chromium нет кодеков H.264).
3. Ловит запросы плеера к видео (HLS/DASH/MP4, Kinescope, YouTube, Vimeo, Rutube)
   и скачивает видео целиком через yt-dlp — не дожидаясь конца эфира.
4. Раз в минуту — скриншот комнаты (слайды, офферы); события комнаты (чат, баннеры) — в журнал.
5. Уходит, когда эфир закончился (или по лимиту времени).
"""
import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from .config import HEADLESS
from .form import submit_form
from .investigation import Investigation
from .persona import Persona

log = logging.getLogger("scout.webinar")
NAME_PROMPT = re.compile(r"представьтесь|как вас зовут|введите (ваше )?имя|ваше имя", re.I)
ENTER_BTN = re.compile(r"войти|вход|продолжить|присоединиться|смотреть|^ok$|^ок$", re.I)
# Адрес комнаты эфира (уход с неё = конец эфира): платформы вебинаров и типичные пути комнат
ROOM_URL = re.compile(r"/pl/webinar|bizon365|webinar\.|/webinar|/room|/live|/efir|/translation|/stream|/broadcast|"
                      r"mts-link|clickmeeting|kinescope|youtube\.com|rutube|vk\.com/video|/web/", re.I)
STALLED = -9  # _run_cmd: процесс замолчал и был убит

# Запросы плеера, по которым видно источник видео
MEDIA_URL = re.compile(
    r"\.m3u8(\?|$)|\.mpd(\?|$)|\.mp4(\?|$)"
    r"|kinescope\.io/(embed/)?[A-Za-z0-9]{6,}|youtube\.com/embed/[\w-]{11}|player\.vimeo\.com/video/\d+"
    r"|rutube\.ru/play/embed/", re.I)
# Мелочь, которая тоже бывает .mp4/.m3u8, но это не эфир
NOT_MEDIA = re.compile(r"data:video|/ads?/|preroll|thumbnail|poster|\.ts(\?|$)|/hls/.*\.(m4s|ts)", re.I)
NOT_VIDEO = re.compile(r"\.(js|css)(\?|$)|^blob:", re.I)  # скрипт плеера / blob — не источник видео

# Подслушиваем события комнаты (Server-Sent Events): чат, смена состояния, баннеры с офферами
SPY_JS = """
(() => {
  const ES = window.EventSource; if (!ES) return;
  window.__scout = []; const seen = new WeakSet();
  const log = (type, e) => { if (seen.has(e)) return; seen.add(e);
    try { window.__scout.push({ type, data: String(e.data).slice(0, 20000), ts: Date.now() }); } catch (x) {} };
  function Spy(url, opts) {
    const es = new ES(url, opts);
    const add = es.addEventListener.bind(es);
    es.addEventListener = (type, fn, ...rest) => add(type, e => { log(type, e); fn(e); }, ...rest);
    add('message', e => log('message', e));
    return es;
  }
  Spy.prototype = ES.prototype; Object.assign(Spy, { CONNECTING: 0, OPEN: 1, CLOSED: 2 });
  window.EventSource = Spy;
})();
"""

VIDEO_EMBED = re.compile(r"youtube\.com/embed|player\.vimeo\.com|rutube\.ru/play/embed|vk\.com/video_ext|vkvideo\.ru/video_ext|"
                         r"kinescope\.io/(embed/)?\w|boomstream\.com|facecast\.net|play\.boomstream", re.I)
ENDED_TEXT = re.compile(r"трансляция (завершена|окончена)|вебинар (завершен|завершён|окончен)|эфир (завершен|завершён|окончен)|"
                        r"мероприятие (завершено|окончено)|broadcast (has )?ended", re.I)
CHATTY = re.compile(r'"(text|message|msg|comment|body|t|mess)"\s*:', re.I)  # похоже на сообщения чата

VIDEO_HOST = re.compile(r"youtube\.com|youtu\.be|vimeo\.com|rutube\.ru|kinescope\.io|vk\.com/video|vkvideo\.ru", re.I)

# Таймер в комнате «Мастер-класс начнётся через 13 часов 40 минут» / «До начала 01:12:30»
COUNTDOWN_HEAD = re.compile(r"начн[её]тся через|начало через|до начала|до старта|до эфира|осталось", re.I)
WAIT_TEXT = re.compile(r"ожидаем начала трансляции|трансляция скоро начн|ожидайте начала трансляции|трансляция ещё не началась|"
                       r"трансляция еще не началась", re.I)
EARLY_MIN = 20  # до начала больше — из комнаты выходим и возвращаемся за 10 минут (autowebinar._run)


def countdown_left(text: str) -> timedelta | None:
    """Сколько осталось до начала по таймеру на странице комнаты (None — таймера нет)."""
    # Число должно стоять сразу после слов таймера (школа-R: страница продажи «…осталось… экономить от 4 часов в день»
    # прочиталась как «начало через 4 ч» — агент 4 раза уходил и возвращался). Слов таймера бывает несколько подряд:
    # «ДО НАЧАЛА ВЕБИНАРА ОСТАЛОСЬ 04:28:54» (школа-D) — берём то, после которого сразу число; раньше смотрели только
    # первое («до начала»), таймер не узнавали, и агент три раза просидел в комнате до таймаута, а эфир в 15:00 пропустил
    tail = None
    for m in COUNTDOWN_HEAD.finditer(text or ""):
        t = text[m.end():m.end() + 160]
        if re.match(r"\s*(вебинара|эфира|трансляции|мастер-класса|урока)?\s*[:—–-]?\s*\d", t, re.I):
            tail = re.sub(r"^\s*(вебинара|эфира|трансляции|мастер-класса|урока)", "", t, flags=re.I)
            break
    if tail is None:
        return None
    tail = tail[:40]
    parts = dict((u[:3].lower(), int(n)) for n, u in re.findall(r"(?<!от )(\d{1,3})\s*(дн|д\b|час|ч\b|мин|м\b|сек|с\b)", tail, re.I))
    if parts:
        return timedelta(days=parts.get("дн", parts.get("д", 0)), hours=parts.get("час", parts.get("ч", 0)),
                         minutes=parts.get("мин", parts.get("м", 0)), seconds=parts.get("сек", parts.get("с", 0)))
    if hms := re.search(r"(?:(\d{1,2})\s*:\s*)?(\d{1,2})\s*:\s*(\d{2})", tail):
        h, mi, se = (int(x or 0) for x in hms.groups())
        return timedelta(hours=h, minutes=mi, seconds=se)
    return None


LIVE = re.compile(r'"state"\s*:\s*"(live|on_air|started|playing)"', re.I)
FINISHED = re.compile(r'"state"\s*:\s*"(finished|ended|closed|archive)"', re.I)


def video_key(url: str) -> str:
    """Один и тот же ролик по разным адресам (метки, токены, разные сервера CDN) — один ключ.
    Автовебинар каждый день крутит тот же файл: по ключу узнаём, что это видео у нас уже есть.
    Скрипт плеера и blob: — не видео, ключа нет (школа-Z: общий player.kinescope.io/…/iframe.player.js у дня 1
    и дня 2 — агент счёл день 2 повтором и ушёл)."""
    if NOT_VIDEO.search(url):
        return ""
    # YouTube — только на его доменах: «v=» бывает и меткой времени (GetCourse: &v=1793001624717)
    for rx, kind in ((r"(?:youtu\.be/|youtube(?:-nocookie)?\.com\S*?(?:[?&]v=|/live/|/embed/|/shorts/))([\w-]{11})", "youtube"),
                     (r"vimeo\.com/(?:video/)?(\d{6,})", "vimeo"),
                     (r"kinescope\.io/(?:embed/)?([\w-]{8,})", "kinescope"),
                     (r"rutube\.ru/(?:play/embed|video)/([\w]{20,})", "rutube"),
                     (r"getcourse\.ru/playlist/([0-9a-f]{20,})", "getcourse"),
                     (r"/fileservice/file/\w+/\w+/(\d+)", "gcfile"),
                     (r"video_ext\.php\?oid=(-?\d+)&id=(\d+)", "vk")):
        if m := re.search(rx, url, re.I):
            return f"{kind}:{'_'.join(m.groups())}"
    # Автовебинары GetCourse: у всех школ и всех дней марафона один адрес (gceuproxy …/get-master-playlist),
    # какой ролик — видно только в токене jwt=. Без этого 2-й день марафона считался бы повтором 1-го
    if m := re.search(r"[?&]jwt=[\w-]+\.([\w-]+)\.", url):
        try:
            claims = json.loads(base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4)))
            if vid := claims.get("video_hash") or claims.get("video_id") or claims.get("hash"):
                return f"gcautoweb:{vid}"
        except Exception:
            pass
    u = urlparse(url)
    # Последний кусок пути — плейлист качества (playlist.m3u8, 480p.mp4_chunk.m3u8, manifest.mpd) — не важен
    path = re.sub(r"/[^/]*\.(m3u8|mpd)$", "", u.path)
    # Номер сервера CDN: x3/x4.play.bizon365.io (школа-T — один ролик), stream2., cdn5., s12.…
    host = re.sub(r"^((www|stream|cdn|edge)\d*|[a-z]{1,3}\d+)\.", "", u.hostname or "")
    return f"{host}{path}"


def recorded_keys(inv: Investigation, skip_rel: str = "") -> dict[str, str]:
    """Ключи видео, которые в этой разведке уже записаны: ключ → папка вебинара."""
    keys = {}
    for st in inv.path.glob("webinar*/state.json"):
        if st.parent.name == skip_rel:
            continue
        try:
            s = json.loads(st.read_text(encoding="utf-8"))
        except Exception:
            continue
        # Записанное с пропусками (поток зависал) не считаем записанным: повтор этого эфира надо писать целиком
        if (s.get("video") or s.get("video_on_drive")) and not s.get("partial"):
            for u in s.get("sources", []):
                if k := video_key(u):
                    keys.setdefault(k, st.parent.name)
    return keys


def _ffmpeg() -> str:
    # Системный ffmpeg надёжнее: статический из imageio-ffmpeg падает (segfault) на потоках GetCourse с content steering
    import shutil
    if sys.platform != "win32" and (sysff := shutil.which("ffmpeg")):
        return sysff
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


class Recorder:
    def __init__(self, inv: Investigation, entry_url: str, max_hours: float, rel: str = "webinar"):
        self.inv = inv
        self.rel = rel  # папка эфира в разведке: webinar, webinar_2, … (у воронки бывает несколько эфиров)
        self.entry_url = entry_url
        self.deadline = time.time() + max_hours * 3600
        self.out = inv.dir(rel)
        self.shots = inv.dir(f"{rel}/shots")
        self.state = {"status": "starting", "entry_url": entry_url, "room_url": "", "started_at": _now(),
                      "sources": [], "video": None, "download": "", "events": 0, "shots": 0, "live_seen": False}
        self.download_task: asyncio.Task | None = None
        self.tried: set[str] = set()  # источники, которые уже пробовали скачать
        self.ctx = None

    def save(self):
        self.inv.write_json(f"{self.rel}/state.json", self.state)

    def status(self, s: str, note: str = ""):
        self.state["status"] = s
        if note:
            self.state["note"] = note
        self.save()

    # ---------- Источник видео ----------
    def on_request(self, url: str, room_url: str, by_type: bool = False):
        """by_type=True — сервер сам сказал, что это видео (Content-Type), адрес может быть любым."""
        # Скачивание уже идёт — дальше плеер просто тянет кусочки того же потока, их не пишем
        # (первые 5 секунд ещё собираем варианты — из них выбирается лучший источник)
        dl = self.state["download"]
        if dl in ("идёт", "готово") or dl.endswith("%") or dl.startswith("пишу"):
            return
        if NOT_VIDEO.search(url) or (not by_type and (not MEDIA_URL.search(url) or NOT_MEDIA.search(url))):
            return
        if re.search(r"[?&]range=|/range/|\.ts(\?|$)|\.m4s(\?|$)", url) or url in self.state["sources"]:
            return
        self.state["sources"].append(url)
        self.state.setdefault("live_at", _now())  # платформы без событий комнаты: старт = появился видеопоток
        self.save()
        log.info("Найден источник видео: %s", url[:200])
        self.inv.log_event("webinar", "source", f"Найден видеопоток: {urlparse(url).netloc}", url=url)
        if not self.download_task or self.download_task.done():
            # Небольшая пауза: плеер обычно сначала просит master.m3u8, потом варианты качества
            self.download_task = asyncio.create_task(self.download(room_url))

    def on_response(self, r, room_url: str):
        """Видео по типу содержимого: HLS/DASH/MP4 узнаём, даже если адрес ни на что не похож
        (автовебинары GetCourse отдают файл с файлового сервера без «.mp4» в адресе)."""
        ct = (r.headers.get("content-type") or "").lower()
        if any(t in ct for t in ("mpegurl", "dash+xml")) or (ct.startswith("video/") and "mp2t" not in ct):
            self.on_request(r.url, room_url, by_type=True)

    def _best_source(self) -> str | None:
        # Заставку (тот же файл по новой подписанной ссылке) второй раз не берём — школа-L: агент дважды скачал
        # 20-минутную заставку, а поток автовебинара get-master-playlist так и не начал писать
        skip = set(self.state.get("preview_keys", []))
        src = [u for u in self.state["sources"] if u not in self.tried and video_key(u) not in skip]
        for rx in (r"master\.m3u8|get-master-playlist", r"\.m3u8|mpegurl", r"\.mpd",
                   r"kinescope|youtube|vimeo|rutube|vk\.com|vkvideo", r"\.mp4", r"."):
            for u in src:
                if re.search(rx, u, re.I):
                    return u
        return None

    async def _run_cmd(self, cmd: list[str], logf, idle: int = 0) -> int:
        """idle — сколько секунд терпеть тишину в выводе: зависший процесс убиваем и возвращаем STALLED."""
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), idle or None)
            except asyncio.TimeoutError:
                # SIGTERM, не kill: ffmpeg ловит его даже посреди зависшего чтения и дописывает индекс mp4 (moov) —
                # без него записанный кусок не открыть
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 30)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                logf.write(f"\n=== {_now()} нет данных {idle} с — процесс завис, остановил\n")
                return STALLED
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            logf.write(line + "\n")
            logf.flush()
            if m := re.search(r"\[download\]\s+([\d.]+%)", line):
                self.state["download"] = m.group(1)
                self.save()
            elif m := re.search(r"time=(\d\d:\d\d:\d\d)", line):  # ffmpeg пишет живой поток — показываем время
                self.state["download"] = f"пишу поток {m.group(1)}"
                self.save()
        return await proc.wait()

    async def _ffmpeg_live(self, url: str, room_url: str, origin: str, ua: str, logf):
        """Живой поток пишем кусками: соединение с CDN виснет (школа-P: 23 мин тишины) — переподключаемся
        в новый кусок, в конце склеиваем всё в video.mp4. Уже начатое видео не затираем."""
        hdr = f"Referer: {room_url}\r\nOrigin: {origin}\r\nUser-Agent: {ua}\r\n"
        opts = ["-rw_timeout", "20000000"]
        if re.search(r"\.m3u8|mpegurl|playlist", url, re.I):  # опции HLS-демуксера; на mp4 ffmpeg с ними не стартует
            opts += ["-http_persistent", "0", "-max_reload", "50"]
        main = self.out / "video.mp4"
        parts = [main] if main.exists() and main.stat().st_size > 1_000_000 else []
        for _ in range(30):
            part = main if not parts else self.out / f"part_{len(parts) + 1}.mp4"
            logf.write(f"\n=== {_now()} ffmpeg {url} → {part.name}\n")
            ff = [_ffmpeg(), "-y", "-loglevel", "info", "-headers", hdr, *opts, "-i", url, "-c", "copy",
                  "-bsf:a", "aac_adtstoasc", str(part)]
            code = await self._run_cmd(ff, logf, idle=180)
            if part.exists() and part.stat().st_size > 1_000_000:
                parts.append(part)
            elif part != main:
                part.unlink(missing_ok=True)
            if code != STALLED:
                break  # поток закончился (или отказал) сам — не зависание
            self.state["partial"] = True
            self.inv.log_event("webinar", "reconnect", "Поток завис — переподключаюсь, пишу дальше отдельным куском")
        if len(parts) > 1:
            lst = self.out / "parts.txt"
            lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
            joined = self.out / "joined.mp4"
            code = await self._run_cmd([_ffmpeg(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                                        "-i", str(lst), "-c", "copy", str(joined)], logf)
            if code == 0 and joined.exists() and joined.stat().st_size > main.stat().st_size:
                joined.replace(main)
                for p in parts[1:]:
                    p.unlink(missing_ok=True)
                lst.unlink(missing_ok=True)
                self.inv.log_event("webinar", "joined", f"Склеил {len(parts)} куска потока в одно видео "
                                                        "(между кусками — пропуски на время зависания)")
            else:
                joined.unlink(missing_ok=True)

    async def download(self, room_url: str):
        await asyncio.sleep(5)
        url = self._best_source()
        if not url:
            return
        # Сверяем с уже записанными эфирами: тот же ролик (повтор автовебинара) второй раз не качаем
        known = recorded_keys(self.inv, self.rel)
        if same := next((known[video_key(u)] for u in self.state["sources"] if video_key(u) in known), None):
            self.state.update(duplicate_of=same, download="уже записано")
            self.save()
            self.inv.log_event("webinar", "duplicate", f"В комнате то же видео, что уже записано в {same} — повтор не качаю",
                               url=url)
            return
        self.tried.add(url)
        origin = f"{urlparse(room_url).scheme}://{urlparse(room_url).netloc}"
        # Куки браузера агента (вход в кабинет школы) — файловые серверы школ без них не отдают видео
        cookies = self.out / "cookies.txt"
        try:
            lines = ["# Netscape HTTP Cookie File"]
            for c in await self.ctx.cookies():
                lines.append("\t".join([c["domain"], "TRUE" if c["domain"].startswith(".") else "FALSE", c["path"],
                                        "TRUE" if c.get("secure") else "FALSE", str(int(c.get("expires") or 0) if (c.get("expires") or 0) > 0 else 0),
                                        c["name"], c["value"]]))
            cookies.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass
        out_tpl = str(self.out / "video.%(ext)s")
        # Подпись ссылки на поток бывает привязана к браузеру (Bizon: wmsAuthSign) — качаем с его User-Agent
        ua = "Mozilla/5.0"
        try:
            ua = await self.ctx.pages[0].evaluate("navigator.userAgent")
        except Exception:
            pass
        ytdlp = [sys.executable, "-m", "yt_dlp", url, "--referer", room_url, "--add-header", f"Origin:{origin}",
                 "--user-agent", ua,
                 "--ffmpeg-location", _ffmpeg(), "--no-part", "--newline", "--no-playlist",
                 # 720p: для анализа хватает, а весит втрое меньше 1080p (3,3 ГБ → ~1 ГБ на 3,5 часа)
                 "-f", "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b", "--merge-output-format", "mp4", "-o", out_tpl]
        if cookies.exists():
            ytdlp += ["--cookies", str(cookies)]
        if re.search(r"\.m3u8|\.mpd|mpegurl|getcourse|/fileservice/", url, re.I):
            ytdlp.append("--force-generic-extractor")  # «умный» экстрактор GetCourse ломается на их потоках (HTTP 500)
        self.state["download"] = "идёт"
        if self.state["status"] == "waiting":  # поток пошёл — эфир идёт, даже если комната молчит (Bizon: школа-I)
            self.state["status"] = "live"
        self.save()
        self.inv.log_event("webinar", "download", "Начал скачивать видео эфира")
        logf = open(self.out / "download.log", "a", encoding="utf-8")
        logf.write(f"\n=== {_now()} yt-dlp {url}\n")
        code = await self._run_cmd(ytdlp, logf, idle=600)
        videos = sorted(self.out.glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
        if code != 0 or not videos:
            # Запасной путь: ffmpeg пишет поток напрямую (живой HLS — до конца эфира)
            await self._ffmpeg_live(url, room_url, origin, ua, logf)
            videos = sorted(self.out.glob("video.*"), key=lambda p: p.stat().st_size, reverse=True)
        logf.close()
        if videos and videos[0].stat().st_size > 1_000_000 and await self._preview(videos[0], url):
            if self._best_source():  # поток эфира мог прийти, пока качалась заставка — берём его сразу
                self.download_task = asyncio.create_task(self.download(room_url))
        elif videos and videos[0].stat().st_size > 1_000_000:
            v = videos[0]
            self.state.update(video=f"{self.rel}/{v.name}", download="готово")
            mb = v.stat().st_size / 2**20
            self.inv.log_event("webinar", "video", f"Видео эфира скачано: {mb:.0f} МБ", files=[f"{self.rel}/{v.name}"])
        else:
            # Не сдаёмся: следующий найденный источник попробуем заново
            self.state["download"] = ""
            self.inv.log_event("webinar", "error", f"Источник не скачался (подробности в {self.rel}/download.log) — жду другой")
            if self._best_source():
                self.download_task = asyncio.create_task(self.download(room_url))
        self.save()

    async def _preview(self, v, url: str = "") -> bool:
        """Короткий ролик-файл до начала трансляции (школа-L: заставка GetCourse 20 мин в комнате за 15 мин до эфира —
        агент скачал её, решил «эфир закончился» и ушёл до начала). Откладываем в preview_N.mp4 и ждём настоящий поток."""
        from .transcribe import _duration
        if self.state["live_seen"] or self.state.get("preview_restored"):
            return False
        minutes = await asyncio.to_thread(_duration, v) / 60
        if not 0 < minutes < PREVIEW_MAX_MIN:
            return False
        dst = self.out / f"preview_{len(self.state.get('previews', [])) + 1}.mp4"
        v.replace(dst)
        self.state.setdefault("previews", []).append(dst.name)
        if url and (k := video_key(url)):  # тот же ролик по другой ссылке — тоже заставка, не качаем снова
            self.state.setdefault("preview_keys", []).append(k)
        self.state.update(download="", preview_at=time.time())
        self.state.pop("live_at", None)  # старт эфира — по настоящему потоку, не по заставке
        self.inv.log_event("webinar", "preview", f"В комнате короткий ролик ({minutes:.0f} мин) — похоже на заставку до эфира: "
                           "отложил его и жду трансляцию", files=[f"{self.rel}/{dst.name}"])
        return True

    async def _introduce(self, page, persona: Persona) -> int:
        """GetCourse: «Пожалуйста, представьтесь» — одно поле имени (туда само подставляется имя из почты с цифрами,
        школа-U) и «Войти». Пишем имя персоны и входим. 1 — окно было."""
        try:
            if not NAME_PROMPT.search(await page.evaluate("document.body ? document.body.innerText : ''")):
                return 0
            for fr in page.frames:
                # Только окно «представьтесь» с одним полем — не поле чата (иначе имя ушло бы сообщением в чат)
                if not await fr.get_by_text(NAME_PROMPT).count():
                    continue
                # Любое поле ввода текста: у GetCourse атрибут type бывает нестандартным (input[type=text] его не видит)
                cand = fr.locator("input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit])"
                                  ":not([type=button]):not([type=password]):not([type=file]), textarea")
                fields = [cand.nth(i) for i in range(await cand.count()) if await cand.nth(i).is_visible()]
                if len(fields) != 1:
                    continue
                field = fields[0]
                name = persona.first_name or persona.data["name"]
                await field.fill(name)
                # Кнопку — по тексту (селектор «button:visible, …» её не находил), не нажалась — из кода страницы
                btn = fr.get_by_text(ENTER_BTN).first
                try:
                    await btn.click(timeout=5000)
                except Exception:
                    if not await fr.evaluate("""() => { const b = [...document.querySelectorAll('button, input[type=submit], a')]
                          .find(e => /войти|вход|продолжить/i.test(e.innerText || e.value || '')); if (b) b.click(); return !!b; }"""):
                        await field.press("Enter")
                await page.wait_for_timeout(6000)
                still = NAME_PROMPT.search(await page.evaluate("document.body ? document.body.innerText : ''"))
                self.inv.log_event("webinar", "checkin", f"Комната спросила имя — агент представился «{name}»"
                                   + (" и вошёл" if not still else ", но окно не закрылось"))
                return 1
        except Exception as e:
            log.warning("Не удалось представиться в комнате: %s", e)
        return 0

    async def _press_play(self, page) -> int:
        """Запустить плеер: видео без звука через код страницы, кнопки play, иначе клик в центр самого большого
        видео/фрейма плеера (клик мышью проходит и во фреймы). 1 — попытка была."""
        js = """() => { let n = 0;
          document.querySelectorAll('video').forEach(v => { if (v.paused) { v.muted = true; v.play().catch(() => {}); n++; } });
          const b = [...document.querySelectorAll('[class*="play" i], [aria-label*="play" i], [aria-label*="воспроизв" i], [title*="воспроизв" i]')]
            .find(e => e.offsetWidth > 20 && e.offsetHeight > 20 && !/pause|playlist|display/i.test(e.className));
          if (b) { b.click(); n++; }
          return n; }"""
        hit = 0
        for fr in page.frames:
            try:
                hit += await fr.evaluate(js)
            except Exception:
                pass
        try:
            box = await page.evaluate("""() => { let best = null;
              for (const e of document.querySelectorAll('video, iframe, [class*="player" i]')) {
                const r = e.getBoundingClientRect();
                if (r.width > 300 && r.height > 150 && (!best || r.width * r.height > best.w * best.h))
                  best = {x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height}; }
              return best; }""")
            if box:
                await page.mouse.click(box["x"], box["y"])
                hit += 1
        except Exception as e:
            log.warning("Клик по плееру не удался: %s", e)
        if hit and not self.state.get("play_clicked"):
            self.state["play_clicked"] = True
            self.inv.log_event("webinar", "play", "Плеер ждал нажатия — агент нажал ▶")
        return 1 if hit else 0

    async def _left_room(self, page, room_url: str) -> bool:
        """Комната сама перевела на другую страницу (после эфира — продажа курса, программа). Сохраняем её:
        HTML + скриншот во всю высоту, ссылку — в лид-магниты (оплату не открываем, только записываем)."""
        url = page.url
        if not url.startswith("http") or ROOM_URL.search(url) or urlparse(url)._replace(query="") == urlparse(room_url)._replace(query=""):
            return False
        if self.state.get("left_to") == url:
            return True
        # Страница входа на эфир с формой («Перейти на эфир», школа-B) — это не «после эфира»: её проходит чекин
        from .form import _rank_forms
        try:
            if await _rank_forms(page):
                return False
        except Exception:
            pass
        self.state["left_to"] = url
        try:
            (self.out / "after_page.html").write_text(await page.content(), encoding="utf-8")
            await page.screenshot(path=self.out / "after_page.png", full_page=True, timeout=120_000)
        except Exception as e:
            log.warning("Страницу после эфира сохранить не удалось: %s", e)
        title = ""
        try:
            title = await page.title()
        except Exception:
            pass
        self.inv.log_event("webinar", "after_page", f"После эфира комната перевела на страницу «{title or urlparse(url).netloc}»",
                           files=[f"{self.rel}/after_page.png", f"{self.rel}/after_page.html"], url=url)
        self.save()
        return True

    async def _checkin_in_room(self, page, persona: Persona) -> int:
        """Форма входа (email/телефон) на странице комнаты → заполняем и жмём «Войти». 1 — попытка была."""
        from .form import _click_submit, _fill, _rank_forms, _submit_button
        try:
            ranked = await _rank_forms(page)
            if not ranked:
                return 0
            # Форма входа, а не чат: в комнате GetCourse первой бывает форма сообщения в чат (1 поле). школа-Y:
            # агент заполнял её («1 полей»), а форма «Добро пожаловать на мастер-класс» (почта, имя, телефон → «Перейти
            # в комнату») оставалась пустой — два дня марафона по 6 часов простояли у входа. Берём форму с почтой/телефоном
            # или с наибольшим числом видимых полей
            async def fields(f):
                try:
                    return await f.locator("input:visible:not([type=hidden]):not([type=checkbox]):not([type=radio])").count()
                except Exception:
                    return 0

            async def contact(f):
                try:
                    return await f.locator("input[type=email], input[type=tel], input[name*=email i], input[name*=phone i], "
                                           "input[placeholder*=почт i], input[placeholder*=mail i], input[placeholder*=телефон i]").count()
                except Exception:
                    return 0
            best, best_key = ranked[0], (-1, -1)
            for r in ranked[:6]:
                k = (await contact(r[1]), await fields(r[1]))
                if k > best_key:
                    best, best_key = r, k
            frame, form, _, _ = best
            filled = await _fill(frame, form, persona)
            await _click_submit(page, await _submit_button(form))
            await page.wait_for_timeout(8000)
            self.inv.log_event("webinar", "checkin", f"Комната попросила вход — агент ввёл свои данные ({len(filled)} полей)")
            return 1
        except Exception as e:
            log.warning("Чекин в комнате не удался: %s", e)
            return 1

    # ---------- Сессия в комнате ----------
    async def run(self, persona: Persona):
        room_url = self.entry_url
        # Zoom: потока для перехвата нет — заходим через веб-клиент и пишем экран со звуком (zoom.py)
        from .zoom import is_zoom
        if is_zoom(self.entry_url):
            from .zoom import record
            await record(self, persona)
            if self.state.get("video"):
                self.state["night_transcribe"] = True
                self.save()
                self.inv.log_event("webinar", "transcribe_queued", f"Расшифрую ночью ({NIGHT[0]:02d}:00–{NIGHT[1]:02d}:00), "
                                                                   "когда ни один эфир не пишется")
            return
        # Чекин: на странице входа форма — заполняем, как на лендинге (один раз; при повторе берём прошлый)
        prev = self.inv.path / self.rel / "checkin" / "submit.json"
        res = json.loads(prev.read_text(encoding="utf-8")) if prev.exists() else None
        if VIDEO_HOST.search(self.entry_url):
            res = {}  # YouTube, Vimeo, Rutube… — форм чекина там нет, сразу смотрим
        elif not (res and res.get("ok")):
            self.status("checkin")
            try:
                # Предел: вход на эфир школа-L повис на 5 часов и держал место в очереди комнат
                res = await asyncio.wait_for(submit_form(self.entry_url, self.inv, persona, name=f"{self.rel}/checkin"),
                                             CHECKIN_MAX)
            except Exception as e:
                log.warning("Чекин не удался (%s) — захожу в комнату без него", e)
                res = {}
        http = [u for u in res.get("chain", []) if u.startswith("http")]
        if http:
            # Комната после входа стирает данные зрителя из адреса — заходим по ссылке, где они ещё есть
            host = urlparse(http[-1]).netloc
            with_data = [u for u in http if urlparse(u).netloc == host and re.search(r"[?&](name|email|phone|k)=", u)]
            room_url = with_data[-1] if with_data else http[-1]
        self.state["room_url"] = room_url
        self.save()

        async with async_playwright() as p:
            browser = None
            for channel in ("chrome", "msedge", None):  # нужны кодеки H.264 — у Chrome/Edge они есть
                try:
                    browser = await p.chromium.launch(channel=channel, headless=HEADLESS,
                                                      args=["--autoplay-policy=no-user-gesture-required"])
                    break
                except Exception:
                    continue
            # С сессией после заявки: эфиры GetCourse пускают только залогиненных учеников
            state = self.inv.path / "browser_state.json"
            ctx = await browser.new_context(viewport={"width": 1280, "height": 760}, locale="ru-RU",
                                            storage_state=str(state) if state.exists() else None)
            from .accounts import ensure_login
            if await ensure_login(ctx, room_url):
                self.inv.log_event("webinar", "login", "Агент вошёл в кабинет школы перед эфиром")
            await ctx.add_init_script(SPY_JS)
            ctx.on("request", lambda r: self.on_request(r.url, room_url))
            ctx.on("response", lambda r: self.on_response(r, room_url))
            seen_req: dict[str, str] = {}  # для разбора незнакомых площадок: какие адреса запрашивала комната
            ctx.on("request", lambda r: len(seen_req) < 3000 and seen_req.setdefault(
                urlparse(r.url).netloc + urlparse(r.url).path[:120], r.resource_type))
            self.ctx = ctx
            page = await ctx.new_page()

            # Чат комнаты: что приходит по WebSocket (Bizon и др.) и в JSON-ответах (GetCourse и др.).
            # Пишем сырое, только похожее на сообщения; разбор — chat.build после эфира
            ws_f = open(self.out / "ws.jsonl", "a", encoding="utf-8")
            xhr_f = open(self.out / "xhr.jsonl", "a", encoding="utf-8")

            def on_ws(ws):
                def frame(payload):
                    if isinstance(payload, bytes):
                        try:
                            payload = payload.decode("utf-8")
                        except UnicodeDecodeError:
                            return
                    # Bizon пишем целиком: в живом эфире в кадре сообщения нет признаков CHATTY, а история чата при входе
                    # большая («Богатый ребёнок»: 3 часа эфира, ни одного кадра в ws.jsonl)
                    bizon = "bizon365" in ws.url
                    if len(payload) < (3_000_000 if bizon else 50_000) and (bizon or CHATTY.search(payload)):
                        ws_f.write(json.dumps({"ts": time.time() * 1000, "url": ws.url[:200], "data": payload},
                                              ensure_ascii=False) + "\n")
                ws.on("framereceived", frame)

            async def on_response(r):
                if r.request.resource_type not in ("xhr", "fetch") or "json" not in r.headers.get("content-type", ""):
                    return
                try:
                    body = await r.text()
                except Exception:
                    return
                if len(body) < 400_000 and CHATTY.search(body):
                    xhr_f.write(json.dumps({"ts": time.time() * 1000, "url": r.url[:200], "data": body},
                                           ensure_ascii=False) + "\n")

            page.on("websocket", on_ws)
            page.on("response", lambda r: asyncio.ensure_future(on_response(r)))
            await page.goto(room_url, wait_until="domcontentloaded", timeout=60_000)
            self.inv.log_event("webinar", "enter", f"Агент зашёл в комнату вебинара {urlparse(room_url).netloc}",
                               url=room_url)
            self.status("waiting")

            events_f = open(self.out / "events.jsonl", "a", encoding="utf-8")
            last_shot, last_check, finished_at = 0.0, 0.0, None
            room_checkins, plays, intros = 0, 0, 0
            tick = [time.time()]

            async def watchdog():
                # Вкладка эфира раздулась до 2 ГБ и зависла: page.evaluate не возвращался 6 часов (школа-B),
                # комната держала место в очереди и память. Нет признаков жизни — закрываем браузер, цикл выйдет сам
                while True:
                    await asyncio.sleep(60)
                    if time.time() - tick[0] > ROOM_STALL:
                        self.inv.log_event("webinar", "stalled", f"Комната не отвечает {ROOM_STALL // 60} мин — закрываю браузер")
                        try:
                            await asyncio.wait_for(browser.close(), 30)
                        except Exception:
                            log.exception("Не закрылся браузер зависшей комнаты")
                        return
            dog = asyncio.create_task(watchdog())
            entered_at, last_reload, reloads = time.time(), 0.0, 0
            while time.time() < self.deadline:
                tick[0] = time.time()
                await asyncio.sleep(5)
                if page.is_closed() or not browser.is_connected():  # браузер комнаты закрыт — сидеть нечего, освобождаем место в очереди
                    self.inv.log_event("webinar", "closed", "Браузер комнаты закрыт — выхожу")
                    break
                try:
                    batch = await page.evaluate("(window.__scout || []).splice(0)")
                except Exception:
                    batch = []
                for e in batch:
                    events_f.write(json.dumps(e, ensure_ascii=False) + "\n")
                    if LIVE.search(e["data"]) and not self.state["live_seen"]:
                        self.state["live_seen"] = True
                        self.state.setdefault("live_at", _now())  # нулевая секунда видео — для чата и разбора
                        self.status("live")
                        self.inv.log_event("webinar", "live", "Эфир начался")
                    if FINISHED.search(e["data"]) and self.state["live_seen"] and not finished_at:
                        finished_at = time.time()
                        self.inv.log_event("webinar", "finished", "Эфир закончился")
                events_f.flush()
                self.state["events"] += len(batch)

                # Кнопка «Смотреть» / включить звук — нажимаем, если комната просит действия
                for label in ("Смотреть", "Войти", "Присоединиться", "Включить звук", "Начать просмотр"):
                    btn = page.get_by_role("button", name=label)
                    try:
                        if await btn.count() and await btn.first.is_visible():
                            await btn.first.click(timeout=2000)
                    except Exception:
                        pass

                if time.time() - last_shot >= 60:
                    last_shot = time.time()
                    try:
                        await page.screenshot(path=self.shots / f"{datetime.now():%H%M%S}.png")
                        self.state["shots"] += 1
                    except Exception:
                        pass
                self.save()

                if time.time() - last_check >= 30:
                    last_check = time.time()
                    # Комната сама просит «Вход на практикум» (имя/почта/телефон) — чекин прямо здесь.
                    # Бывает после перезапуска: прошлый чекин был в другом браузере, и комната его не помнит
                    if not self.state["sources"]:
                        # Окно «представьтесь» может вернуться после перезагрузки комнаты — на него до 10 попыток;
                        # общий вход по форме — только если окна имени нет (он жал «Войти» с именем из цифр)
                        if intros < 10 and (n := await self._introduce(page, persona)):
                            intros += n
                        elif room_checkins < 3:
                            room_checkins += await self._checkin_in_room(page, persona)
                    # Плеер ждёт клика по ▶ (GetCourse: «Трансляция началась» и кнопка) — без этого нет потока
                    if not self.state["sources"] and plays < 10:
                        plays += await self._press_play(page)
                    # Комната увела на другую страницу (продажа курса, программа) — эфир кончился: сохраняем её и уходим
                    if not finished_at and self.state["shots"] >= 3 and await self._left_room(page, room_url):
                        finished_at = time.time() - 170  # на странице продажи ждать нечего — выходим почти сразу
                    # Видеоплеер во фрейме (VK Видео, Rutube, Kinescope…) — его адрес и есть источник
                    for fr in page.frames:
                        if VIDEO_EMBED.search(fr.url or ""):
                            self.on_request(fr.url, room_url, by_type=True)
                    # «Трансляция завершена» на странице — эфир кончился, даже если комната молчит
                    try:
                        txt = await page.evaluate("document.body ? document.body.innerText : ''")
                    except Exception:
                        txt = ""
                    # Таймер «начнётся через 13 часов» — сидеть и снимать экран нечего: выходим, придём за 10 минут
                    left = None if self.state["sources"] or self.state["live_seen"] else countdown_left(txt)
                    if left and left > timedelta(minutes=EARLY_MIN):
                        at = datetime.now() + left
                        self.state["later_at"] = at.isoformat(timespec="minutes")
                        h, m = divmod(round(left.total_seconds() / 60), 60)
                        self.inv.log_event("webinar", "later", f"В комнате таймер: начало через {h} ч {m} мин "
                                           f"({at:%d.%m %H:%M}) — выхожу, вернусь за 10 минут до начала")
                        break
                    # школа-R: 4 часа живого эфира у агента висело «Ожидаем начала трансляции», чат шёл, поток не пришёл
                    # ни разу. Плеер GetCourse не подхватил старт — после 10 минут ожидания перезагружаем раз в 5 минут
                    if (not self.state["sources"] and WAIT_TEXT.search(txt) and time.time() - entered_at > 600
                            and time.time() - last_reload > 300 and reloads < 30):
                        last_reload = time.time()
                        reloads += 1
                        try:
                            await page.reload(wait_until="domcontentloaded", timeout=60_000)
                            plays = 0  # после перезагрузки снова жмём ▶
                            if reloads == 1:
                                self.inv.log_event("webinar", "reload", "Трансляция не грузится («Ожидаем начала трансляции») — "
                                                   "перезагружаю комнату раз в 5 минут")
                        except Exception as e:
                            log.info("Перезагрузка комнаты: %s", e)
                    if not finished_at and self.state["shots"] >= 10 and ENDED_TEXT.search(txt):
                        finished_at = time.time()
                        self.inv.log_event("webinar", "finished", "Эфир закончился (на странице: «трансляция завершена»)")
                # Заставку отложили, а трансляции так и нет час — значит, ролик и был эфиром (короткий повтор)
                if (not self.state["video"] and self.state.get("preview_at") and time.time() - self.state["preview_at"] > 3600
                        and (not self.download_task or self.download_task.done())):
                    first = self.out / self.state["previews"][0]
                    first.replace(self.out / "video.mp4")
                    self.state["previews"].pop(0)
                    self.state.update(video=f"{self.rel}/video.mp4", download="готово", preview_restored=True)
                    self.inv.log_event("webinar", "video", "Трансляции после ролика нет час — считаю эфиром сам ролик",
                                       files=[f"{self.rel}/video.mp4"])
                # Комната без своих событий (Bizon, YouTube…): видео скачано целиком = эфир закончился
                if (not finished_at and self.state["events"] == 0 and self.download_task
                        and self.download_task.done() and self.state["video"]):
                    finished_at = time.time()
                    self.inv.log_event("webinar", "finished", "Видео эфира скачано целиком — эфир закончился")
                if self.state.get("duplicate_of"):  # это повтор уже записанного — в комнате делать нечего
                    break
                # Уходим через 3 минуты после конца эфира (пусть успеют показать финальный оффер)
                if finished_at and time.time() - finished_at > 180:
                    break
            dog.cancel()
            events_f.close()
            try:  # браузер мог закрыть сторож зависшей комнаты
                await asyncio.wait_for(page.screenshot(path=self.shots / f"{datetime.now():%H%M%S}_final.png"), 30)
                await asyncio.wait_for(browser.close(), 30)
            except Exception:
                pass
            ws_f.close()
            xhr_f.close()
            (self.out / "requests.txt").write_text("\n".join(f"{t}\t{u}" for u, t in sorted(seen_req.items())), encoding="utf-8")

        if self.download_task:
            self.status("downloading")
            await self.download_task
        if self.state.get("later_at") and not self.state["video"]:
            self.status("later")
            self.inv.log_event("webinar", "leave", "Агент вышел из комнаты вебинара до начала")
            return
        self.status("done" if self.state["video"] else "duplicate" if self.state.get("duplicate_of") else ("no_video" if self.state["live_seen"] else "timeout"))
        self.inv.log_event("webinar", "leave", "Агент вышел из комнаты вебинара")
        try:
            from .analysis import rebuild
            res = rebuild(self.out)
            if res.get("chat_total"):
                self.inv.log_event("webinar", "chat", f"Сохранён чат эфира: {res['chat_total']} сообщений",
                                   files=[f"{self.rel}/chat.txt"])
        except Exception:
            log.exception("Разбор чата не удался")
        if self.state["video"]:
            # Расшифровка — ночью (night_loop): whisper занимает все ядра, а днём идут эфиры. И не внутри attend:
            # иначе эфир держит место в очереди комнат часами (школа-B пропустили так)
            self.state["night_transcribe"] = True
            self.save()
            self.inv.log_event("webinar", "transcribe_queued", f"Расшифрую ночью ({NIGHT[0]:02d}:00–{NIGHT[1]:02d}:00), "
                                                               "когда ни один эфир не пишется")


_bg: set[asyncio.Task] = set()  # расшифровки в фоне (ссылки держим, чтобы задачи не собрал сборщик мусора)
AUTO_TRANSCRIBE_MIN = 15  # короче — сам не расшифровывает (обрезки, ролики из воронки); вручную из панели — любое
PREVIEW_MAX_MIN = 30  # ролик-файл короче, пока трансляции не было, — заставка до эфира, не сам эфир
ROOM_STALL = 600  # комната молчит дольше (цикл не крутится) — браузер завис, закрываем
CHECKIN_MAX = 600  # вход на эфир (форма чекина) дольше — бросаем и идём в комнату без него
NIGHT = (1, 7)  # окно ночных расшифровок: новую начинаем только с 01:00 до 07:00
ACTIVE = ("starting", "checkin", "waiting", "live", "downloading")


def _recording_now() -> bool:
    """Пишется ли сейчас хоть один эфир. Комната сохраняет state.json каждые 5 с — статус из файла, не тронутого
    10 минут, остался от оборванного захода и расшифровку не держит."""
    from .config import INVESTIGATIONS_DIR
    for st_p in INVESTIGATIONS_DIR.glob("*/webinar*/state.json"):
        try:
            if time.time() - st_p.stat().st_mtime < 600 and json.loads(st_p.read_text(encoding="utf-8")).get("status") in ACTIVE:
                return True
        except Exception:
            continue
    return False


def _night_next():
    """Следующее видео ночной очереди: сначала главный аккаунт, внутри — по порядку записи."""
    from .autowebinar import is_main
    from .config import INVESTIGATIONS_DIR
    queue = []
    for st_p in INVESTIGATIONS_DIR.glob("*/webinar*/state.json"):
        try:
            if json.loads(st_p.read_text(encoding="utf-8")).get("night_transcribe"):
                queue.append((not is_main(st_p.parent.parent.name), st_p.stat().st_mtime, st_p))
        except Exception:
            continue
    return min(queue, key=lambda q: q[:2])[2] if queue else None


async def night_loop():
    """Ночная очередь расшифровок: видео с флагом night_transcribe — по одному, после каждого выбираем заново."""
    while True:
        await asyncio.sleep(600)
        while NIGHT[0] <= datetime.now().hour < NIGHT[1] and not _recording_now() and (st_p := _night_next()):
            try:
                await transcribe_inv(Investigation(st_p.parent.parent), st_p.parent.name, min_minutes=AUTO_TRANSCRIBE_MIN)
            except Exception:
                log.exception("Ночная расшифровка %s упала", st_p)
            st = json.loads(st_p.read_text(encoding="utf-8"))  # после расшифровки файл переписан (video_on_drive)
            st.pop("night_transcribe", None)
            st_p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


async def transcribe_inv(inv: Investigation, rel: str = "webinar", min_minutes: float = 0):
    """Расшифровка видео эфира — в отдельном потоке, чтобы агент продолжал работать."""
    from .transcribe import _duration, transcribe
    video = inv.path / json.loads((inv.path / rel / "state.json").read_text(encoding="utf-8"))["video"]
    minutes = await asyncio.to_thread(_duration, video) / 60 if min_minutes else 0
    if min_minutes and 0 < minutes < min_minutes:  # длительность не прочиталась (0) — расшифровываем
        inv.log_event("webinar", "transcribe_skip", f"Видео {minutes:.0f} мин — короче {min_minutes} мин, не расшифровываю "
                      "(можно вручную кнопкой в панели)")
    else:
        inv.log_event("webinar", "transcribe", "Начал расшифровку вебинара")
        try:
            res = await asyncio.to_thread(transcribe, video)
            inv.log_event("webinar", "transcribed", f"Вебинар расшифрован: {res['segments']} фрагментов",
                          files=[f"{rel}/transcript.txt"])
        except Exception as e:
            log.exception("Расшифровка упала")
            inv.log_event("webinar", "error", f"Расшифровка не удалась: {e}")
    # Разбор: где начинается продажа, цены с таймкодами, активность чата
    try:
        from .analysis import rebuild
        res = rebuild(inv.path / rel)
        if res.get("sales_start_ts"):
            inv.log_event("webinar", "sales", f"Продажа на эфире начинается примерно с {res['sales_start_ts']}")
    except Exception:
        log.exception("Разбор эфира не удался")
    # Видео больше не нужно на сервере — на Google Диск (текст расшифровки остаётся и тут, и там)
    from .storage import offload_video
    await offload_video(inv, rel)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _room_busy(inv: Investigation, rel: str) -> bool:
    """В этой папке уже пишет другой живой процесс: служба и отдельный заход писали один video.mp4.
    Метка room.pid — номер процесса комнаты; перезапуск службы её не держит (старого процесса уже нет)."""
    lock = inv.dir(rel) / "room.pid"
    try:
        pid = int(lock.read_text())
        if pid != os.getpid():
            os.kill(pid, 0)
            return True
    except (OSError, ValueError):
        pass
    lock.write_text(str(os.getpid()))
    return False


async def attend(inv: Investigation, entry_url: str, max_hours: float = 5, rel: str = "webinar") -> dict:
    from .magnets import is_payment
    if is_payment(entry_url):  # ссылка оплаты/заказа — не комната; переход создаёт заказ на агента
        inv.log_event("webinar", "skip", "Ссылка ведёт на оплату — это не эфир, не открываю", url=entry_url)
        return {"status": "error", "video": None, "error": "ссылка оплаты"}
    if _room_busy(inv, rel):
        inv.log_event("webinar", "duplicate", f"В {rel} уже пишет другая комната — вторую не открываю", url=entry_url)
        return {"status": "duplicate", "video": None, "duplicate_of": rel}
    rec = Recorder(inv, entry_url, max_hours, rel)
    rec.save()
    try:
        await rec.run(Persona.load(inv))
    except Exception as e:
        log.exception("Вебинар упал")
        rec.status("error", str(e)[:300])
        inv.log_event("webinar", "error", f"Запись вебинара прервалась: {e}")
    return rec.state
