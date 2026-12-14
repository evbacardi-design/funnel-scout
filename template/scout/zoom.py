"""Эфиры в Zoom: заход через веб-клиент Zoom и запись экрана со звуком.

В Zoom нет видеопотока (m3u8/mp4), который можно перехватить, как у Bizon/GetCourse/Kinescope: картинка и звук идут
по WebRTC прямо в страницу. Поэтому пишем то, что видит и слышит агент:
  невидимый экран Xvfb :N  +  своя «колонка» PulseAudio (null-sink)  +  настоящий Chrome не в headless
  →  ffmpeg x11grab + pulse  →  video.mp4 (фрагментированный: файл цел, даже если запись оборвётся).

школа-S: «Ссылка на вход: https://us06web.zoom.us/j/899…?pwd=…», «мест в зуме всего 100» — агент зашёл
по ссылке, увидел «Регистрация в конференции» и через 3 минуты вышел, ничего не записав.

Ничего не платим и камеру/микрофон не включаем: Chrome получает поддельные устройства, в Zoom агент зритель.
"""
import asyncio
import logging
import os
import re
import shutil
import signal
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from playwright.async_api import async_playwright

log = logging.getLogger("scout.zoom")

ZOOM_URL = re.compile(r"https?://([\w-]+\.)?zoom\.us/(j|w|s|wc|my|meeting/register|webinar/register)/", re.I)
SIZE = (1280, 720)
FPS = 5  # лекция — слайды и говорящая голова: 5 кадров в секунду хватает, процессор нужен эфирам и whisper
ENDED = re.compile(r"(meeting|webinar)\s+(has\s+been\s+)?ended|конференци\w+\s+(была\s+)?заверш|вебинар\w*\s+(был\s+)?заверш|"
                   r"host\s+has\s+ended|организатор\s+заверш|this meeting has been ended", re.I)
WAITING = re.compile(r"waiting for (the )?host|host will let you in|ожидани\w+\s+(организатора|начала)|"
                     r"организатор\s+(скоро\s+)?(впустит|начн)|not started|ещё не начал|еще не начал|will begin soon", re.I)
FATAL = re.compile(r"passcode (is )?wrong|неверн\w+\s+(код|пароль)|invalid meeting|meeting id is not valid|"
                   r"идентификатор\s+конференции\s+недейств|has reached (its )?capacity|достигнут\w* (лимит|максимум)", re.I)
JOIN_TEXT = re.compile(r"^(join|войти|присоединиться|вход)$", re.I)
AUDIO_TEXT = re.compile(r"join audio by computer|join with computer audio|войти с использованием звука компьютера|"
                        r"звук компьютера|подключить звук", re.I)
REGISTER_TEXT = re.compile(r"^(register|зарегистрироваться|регистрация)$", re.I)


def is_zoom(url: str) -> bool:
    return bool(ZOOM_URL.search(url or ""))


def web_client_url(url: str) -> str:
    """Ссылка приглашения → веб-клиент Zoom в браузере (без приложения). Регистрацию открываем как есть."""
    u = urlparse(url)
    if re.search(r"/(meeting|webinar)/register/|/wc/", u.path):
        return url
    m = re.search(r"/(?:j|w|s)/(\d{9,12})", u.path)
    if not m:
        return url
    q = {k: v[0] for k, v in parse_qs(u.query).items() if k in ("pwd", "tk", "uname", "email")}
    return f"https://app.zoom.us/wc/{m.group(1)}/join" + (f"?{urlencode(q)}" if q else "")


def _free_display() -> int:
    for n in range(91, 140):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise RuntimeError("нет свободного номера экрана Xvfb")


async def _run(*cmd: str) -> str:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await p.communicate()
    return out.decode(errors="replace").strip()


class _Screen:
    """Невидимый экран + своя звуковая «колонка» на время одного эфира."""

    def __init__(self, tag: str):
        self.tag = re.sub(r"\W", "_", tag)[-40:]
        self.display = _free_display()
        self.xvfb = None
        self.sink_module = ""

    async def __aenter__(self):
        if not shutil.which("Xvfb") or not shutil.which("pactl"):
            raise RuntimeError("для записи Zoom на сервере нужны Xvfb и pulseaudio (apt install xvfb pulseaudio)")
        self.xvfb = await asyncio.create_subprocess_exec(
            "Xvfb", f":{self.display}", "-screen", "0", f"{SIZE[0]}x{SIZE[1]}x24", "-nolisten", "tcp",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.sleep(1.5)
        # Один pulseaudio на пользователя службы; у каждого эфира — своя колонка, чтобы звук эфиров не смешивался.
        # У службы systemd нет сеанса пользователя — pulseaudio нужна своя папка для сокета
        if not os.environ.get("XDG_RUNTIME_DIR"):
            rt = f"/tmp/scout-xdg-{os.getuid()}"
            os.makedirs(rt, mode=0o700, exist_ok=True)
            os.environ["XDG_RUNTIME_DIR"] = rt
        chk = await asyncio.create_subprocess_exec("pulseaudio", "--check", stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
        if await chk.wait() != 0:  # 0 — уже запущен (текст ответа не годится: «Daemon not running» содержит «running»)
            await _run("pulseaudio", "--start", "--exit-idle-time=-1")
            await asyncio.sleep(1)
        self.sink = f"zoom_{self.tag}"
        self.sink_module = await _run("pactl", "load-module", "module-null-sink", f"sink_name={self.sink}",
                                      f"sink_properties=device.description={self.sink}")
        return self

    async def __aexit__(self, *exc):
        if self.sink_module.isdigit():
            await _run("pactl", "unload-module", self.sink_module)
        if self.xvfb and self.xvfb.returncode is None:
            self.xvfb.terminate()
            try:
                await asyncio.wait_for(self.xvfb.wait(), 10)
            except Exception:
                self.xvfb.kill()


async def _click_text(page, rx: re.Pattern) -> bool:
    """Кнопка или ссылка по тексту — в странице и во фреймах (веб-клиент Zoom живёт во фрейме #webclient)."""
    for fr in page.frames:
        try:
            for el in await fr.query_selector_all("button, a, [role=button], input[type=submit]"):
                t = " ".join(((await el.inner_text()) or (await el.get_attribute("value")) or "").split())
                if t and rx.search(t) and await el.is_visible() and await el.is_enabled():
                    await el.click(timeout=5000)
                    return True
        except Exception:
            continue
    return False


async def _fill_first(page, selectors: list[str], value: str) -> bool:
    for fr in page.frames:
        for sel in selectors:
            try:
                el = await fr.query_selector(sel)
                if el and await el.is_visible() and await el.is_editable():
                    await el.fill(value)
                    return True
            except Exception:
                continue
    return False


async def _text(page) -> str:
    out = []
    for fr in page.frames:
        try:
            out.append(await fr.evaluate("document.body ? document.body.innerText : ''"))
        except Exception:
            continue
    return "\n".join(out)


async def _not_robot(page) -> str:
    """Проверка Google «Я не робот» на регистрации Zoom. Агент её НЕ проходит (ни галочку, ни картинки) — это защита
    от ботов; регистрацию тогда делает человек на почту агента. "challenge" — проверка есть, "" — нет."""
    return "challenge" if any("recaptcha" in f.url and "/anchor" in f.url for f in page.frames) else ""


async def _register(page, persona, rec) -> str:
    """Страница регистрации Zoom («Регистрация в конференции»): имя, фамилия, почта → «Зарегистрироваться».
    "ok" — зарегистрировались (и, если Zoom дал ссылку, ушли по ней), "captcha" — нужен человек, "fail" — не вышло."""
    name = persona.data.get("name", "").split()
    first, last = (name + ["", ""])[0], " ".join(name[1:]) or "-"
    email = persona.data.get("email", "")
    ok = await _fill_first(page, ["#question_first_name", "input[name=first_name]", "input[aria-label*='имя' i]",
                                  "input[aria-label*='first' i]"], first)
    await _fill_first(page, ["#question_last_name", "input[name=last_name]", "input[aria-label*='фамил' i]",
                             "input[aria-label*='last' i]"], last)
    await _fill_first(page, ["#question_email", "input[name=email]", "input[type=email]"], email)
    await _fill_first(page, ["#question_confirm_email", "input[name=confirm_email]"], email)
    if not ok:
        return "fail"
    if await _not_robot(page) == "challenge":
        await page.screenshot(path=rec.out / "zoom_captcha.png")
        return "captcha"
    if not await _click_text(page, REGISTER_TEXT):
        return "fail"
    await page.wait_for_timeout(8000)
    if await _not_robot(page) == "challenge":  # невидимая проверка сработала уже после нажатия
        await page.screenshot(path=rec.out / "zoom_captcha.png")
        return "captcha"
    if re.search(r"/register/", page.url) and re.search(r"Зарегистрироваться|Register", await _text(page))             and not re.search(r"зарегистрирован|registration (is )?(approved|confirmed)|подтвержд", await _text(page), re.I):
        return "fail"
    rec.inv.log_event("webinar", "checkin", "Zoom попросил регистрацию — агент зарегистрировался (имя и почта агента)")
    # После регистрации Zoom даёт личную ссылку входа — идём по ней в веб-клиент (её же пришлют на почту агента)
    for fr in page.frames:
        try:
            links = await fr.eval_on_selector_all("a[href*='zoom.us/']", "els => els.map(e => e.href)")
        except Exception:
            continue
        for h in links:
            if re.search(r"/(j|w)/\d+", h):
                await page.goto(web_client_url(h), wait_until="domcontentloaded", timeout=60_000)
                return "ok"
    return "ok"


async def record(rec, persona) -> None:
    """Zoom-эфир для Recorder: заходит, пишет экран+звук до конца эфира (или до rec.deadline), сохраняет video.mp4."""
    url = web_client_url(rec.entry_url)
    rec.state.update(room_url=url, platform="zoom")
    rec.status("checkin")
    video = rec.out / "video.mp4"
    ff = None
    started = None
    async with _Screen(rec.inv.path.name + rec.rel) as scr:
        env = {**os.environ, "DISPLAY": f":{scr.display}", "PULSE_SINK": scr.sink}
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                channel="chrome", headless=False, env=env,
                args=[f"--window-size={SIZE[0]},{SIZE[1]}", "--window-position=0,0", "--kiosk",
                      "--autoplay-policy=no-user-gesture-required", "--use-fake-ui-for-media-stream",
                      "--use-fake-device-for-media-stream", "--disable-notifications"])
            ctx = await browser.new_context(no_viewport=True, locale="ru-RU", permissions=["microphone", "camera"])
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(5000)
                rec.inv.log_event("webinar", "enter", "Агент открыл Zoom в браузере (веб-клиент)", url=url)
                joined = audio = False
                reg_tries = 0
                last_shot = 0.0
                waiting_logged = False
                while time.time() < rec.deadline:
                    if page.is_closed():
                        break
                    text = await _text(page)
                    if FATAL.search(text):
                        rec.state["error"] = (FATAL.search(text).group(0))[:120]
                        rec.inv.log_event("webinar", "error", f"Zoom не пустил: «{rec.state['error']}»")
                        break
                    if started and ENDED.search(text):
                        rec.inv.log_event("webinar", "ended", "Zoom: организатор завершил эфир")
                        break
                    await _click_text(page, re.compile(r"^(accept cookies|принять( все)?|accept all)", re.I))
                    if re.search(r"/(meeting|webinar)/register/", page.url):
                        res = await _register(page, persona, rec)
                        reg_tries += 1
                        if res == "captcha":
                            rec.state["error"] = "Zoom: проверка «Я не робот» — нужна ручная регистрация"
                            rec.inv.log_event("webinar", "error", "Zoom просит пройти проверку «Я не робот» — агент её не проходит. Зарегистрируйте "
                                              "на эфир почту агента вручную и вставьте личную ссылку из письма Zoom "
                                              "кнопкой «🎥 Зайти на эфир по ссылке»",
                                              files=[f"{rec.rel}/zoom_captcha.png"], url=page.url)
                            break
                        if res != "ok" and reg_tries >= 3:
                            rec.state["error"] = "Zoom: регистрация не прошла"
                            rec.inv.log_event("webinar", "error", "Zoom: регистрация не прошла за 3 попытки", url=page.url)
                            break
                        await asyncio.sleep(10)
                        continue
                    if not joined:
                        await _fill_first(page, ["#input-for-name", "input[name=inputname]", "#inputname",
                                                 "input[placeholder*='name' i]", "input[placeholder*='имя' i]"],
                                          persona.data.get("name", "Анна"))
                        await _fill_first(page, ["#input-for-email", "input[type=email]", "input[placeholder*='mail' i]"],
                                          persona.data.get("email", ""))
                        if await _click_text(page, JOIN_TEXT):
                            joined = True
                            rec.inv.log_event("webinar", "checkin", "Zoom: агент ввёл имя и нажал «Войти»")
                            await page.wait_for_timeout(8000)
                            continue
                    if not audio and await _click_text(page, AUDIO_TEXT):
                        audio = True
                        rec.inv.log_event("webinar", "audio", "Zoom: подключил звук компьютера")
                    if WAITING.search(text) and not started:
                        if not waiting_logged:
                            rec.status("waiting")
                            rec.inv.log_event("webinar", "waiting", "Zoom: жду начала эфира / пока организатор впустит")
                            waiting_logged = True
                    elif joined and not ff:
                        # В комнате (нет ожидания) — включаем запись экрана и звука
                        ff = await asyncio.create_subprocess_exec(
                            shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error",
                            "-f", "x11grab", "-video_size", f"{SIZE[0]}x{SIZE[1]}", "-framerate", str(FPS),
                            "-i", f":{scr.display}", "-f", "pulse", "-i", f"{scr.sink}.monitor",
                            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
                            "-c:a", "aac", "-b:a", "96k", "-movflags", "+frag_keyframe+empty_moov",
                            str(video), stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.DEVNULL, stderr=open(rec.out / "download.log", "ab"))
                        started = time.time()
                        rec.state.update(live_seen=True, live_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), download="запись экрана Zoom")
                        rec.status("live")
                        rec.inv.log_event("webinar", "live", "Zoom: эфир идёт — пишу экран и звук")
                    if ff and ff.returncode is not None:
                        rec.inv.log_event("webinar", "error", "Запись экрана Zoom остановилась сама — см. download.log")
                        break
                    if time.time() - last_shot > 60:
                        last_shot = time.time()
                        try:
                            await page.screenshot(path=rec.shots / f"{time.strftime('%H%M%S')}.png", timeout=30_000)
                            rec.state["shots"] = rec.state.get("shots", 0) + 1
                        except Exception:
                            pass
                        rec.save()
                    await asyncio.sleep(10)
            except Exception as e:
                log.exception("Zoom: комната упала")
                rec.state["error"] = str(e).splitlines()[0][:300]
            finally:
                if ff and ff.returncode is None:
                    try:
                        ff.stdin.write(b"q")  # ffmpeg сам закрывает файл
                        await ff.stdin.drain()
                        await asyncio.wait_for(ff.wait(), 30)
                    except Exception:
                        ff.send_signal(signal.SIGINT)
                        try:
                            await asyncio.wait_for(ff.wait(), 30)
                        except Exception:
                            ff.kill()
                try:
                    await browser.close()
                except Exception:
                    pass
    minutes = (time.time() - started) / 60 if started else 0
    if video.exists() and video.stat().st_size > 1_000_000 and minutes >= 3:
        rec.state["video"] = video.name
        rec.state["duration_min"] = round(minutes)
    rec.status("done" if rec.state.get("video") else "no_video" if started else "timeout")
    rec.inv.log_event("webinar", "leave", f"Агент вышел из Zoom" + (f" — записано {minutes:.0f} мин" if rec.state.get("video") else ""),
                      files=[f"{rec.rel}/video.mp4"] if rec.state.get("video") else [])
