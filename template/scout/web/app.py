"""Локальная панель разведчика: python -m scout ui → http://127.0.0.1:8765"""
import json
import os
import re
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory

from ..agent import Agent
from ..config import INVESTIGATIONS_DIR
from ..investigation import DEFAULT_OWNER, copy_of

from .. import autowebinar, creatives, insights, miro, offers, seo
from . import auth

HERE = Path(__file__).parent
app = Flask(__name__, static_folder=None)
auth.setup(app)
agent: Agent | None = None

# Запущенные разведки: id → {url, status, started, error}
jobs: dict[str, dict] = {}


def _read_jsonl(p: Path) -> list:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _inv_dir(name: str) -> Path:
    d = (INVESTIGATIONS_DIR / name).resolve()
    if d.parent != INVESTIGATIONS_DIR.resolve() or not d.is_dir() or not auth.can_see(d):
        abort(404)  # чужая разведка — как будто её нет
    if orig := copy_of(d):  # папка-ссылка на разведку другого участника — всё из оригинала
        return _inv_dir(orig)
    return d


WEBINAR_DIR = re.compile(r"^webinar(_\d+)?$")


def _rel() -> str:
    """Какой эфир разведки: ?w=webinar_2 (по умолчанию первый)."""
    rel = request.args.get("w", "webinar")
    if not WEBINAR_DIR.match(rel):
        abort(400)
    return rel


def _webinars(d: Path) -> list[dict]:
    out = []
    for w in sorted((x for x in d.iterdir() if x.is_dir() and WEBINAR_DIR.match(x.name)),
                    key=lambda x: int(x.name.split("_")[1]) if "_" in x.name else 1):
        st = _read_json(w / "state.json")
        if st:
            an = _read_json(w / "analysis.json") or {}
            an.pop("sales_curve", None)
            out.append({**st, "rel": w.name, "transcript": _read_json(w / "transcript_state.json"), "analysis": an})
    # По порядку эфиров (когда агент зашёл), а не по номеру папки: «Вебинар 1» — самый ранний
    return sorted(out, key=lambda w: w.get("started_at") or "")


def _short(d: Path) -> dict:
    meta = _read_json(d / "meta.json", {})
    links = _read_json(d / "landing" / "links.json")
    tg_state = _read_json(d / "telegram" / "state.json")
    bot = (tg_state or {}).get("bot_username")
    for c in (links or {}).get("chains", []):
        if c.get("telegram") and not bot:
            bot = c["telegram"]["username"]
    title = (links or {}).get("title") or ""
    if not links:  # разведка по ссылке на Telegram: канал или бот
        first = next(iter(sorted((d / "magnets").glob("*/meta.json"))), None) if (d / "magnets").exists() else None
        title = ((_read_json(first) or {}).get("title") if first else "") or (f"Бот @{bot}" if bot else "")
    return {
        "name": d.name,
        "url": meta.get("source_url", ""),
        "created": meta.get("created_at", ""),
        "by": meta.get("created_by", ""),
        "drive": meta.get("drive_url", ""),
        "title": title,
        "platforms": (links or {}).get("platforms", []),
        "bot": bot,
        "live": tg_state is not None,  # агент ведёт переписку с ботом
        "priority": autowebinar.is_priority(d.name),  # важная: эфиры вне очереди
        "ok": links is not None,
    }


@app.get("/")
def index():
    # Без кэша: после выкладки браузер должен сразу брать новую панель (иначе видны старые кнопки)
    r = send_from_directory(HERE, "index.html")
    r.headers["Cache-Control"] = "no-store"
    return r


@app.get("/api/investigations")
def list_investigations():
    items = []
    if INVESTIGATIONS_DIR.exists():
        # Папки-ссылки не показываем — вместо них в списке сама разведка-оригинал (её открывает can_see)
        dirs = sorted((d for d in INVESTIGATIONS_DIR.iterdir() if d.is_dir() and not copy_of(d) and auth.can_see(d)),
                      reverse=True)
        items = [_short(d) for d in dirs]
    running = [
        {"id": k, **{x: v[x] for x in ("url", "status", "started", "error")}}
        for k, v in jobs.items() if v["status"] in ("running", "error") and v.get("owner", "") == auth.current_login()
    ]
    return jsonify({"items": items, "jobs": running, "activity": _activity(items)})


@app.get("/api/banks")
def banks_market():
    """Вкладка «🏦 Банки»: какие банки и рассрочки подключают школы — по всем видимым разведкам.
    Школа = домен разведки (у одной школы бывает несколько разведок — считаем один раз)."""
    # Главный аккаунт видит рынок целиком — разведки всех участников 
    everyone = (auth.current_login() or DEFAULT_OWNER) == DEFAULT_OWNER
    dirs = [d for d in INVESTIGATIONS_DIR.iterdir() if d.is_dir() and not copy_of(d) and (everyone or auth.can_see(d))] \
        if INVESTIGATIONS_DIR.exists() else []
    schools: dict[str, dict] = {}
    for d in sorted(dirs):
        try:
            found = offers.banks(d)
        except Exception:
            continue
        s = _short(d)
        key = d.name.split("_", 2)[-1].removeprefix("www.")
        sc = schools.setdefault(key, {"school": key, "title": s.get("title") or key, "invs": [], "banks": {}, "pay_pages": 0})
        sc["invs"].append(d.name)
        sc["pay_pages"] += len([p for p in offers.pages(d) if not p.get("error") and not p.get("expired")])
        for b in found:
            sc["banks"].setdefault(b["name"], {"kind": b["kind"], "where": set()})["where"].update(b["where"])
    total = len(schools)
    with_pay = sum(1 for s in schools.values() if s["pay_pages"])
    agg: dict[str, dict] = {}
    for s in schools.values():
        for name, b in s["banks"].items():
            a = agg.setdefault(name, {"name": name, "kind": b["kind"], "schools": [], "on_pay": 0})
            a["schools"].append(s["school"])
            a["on_pay"] += any(w.startswith(("оплата", "после эфира")) for w in b["where"])
    top = sorted(agg.values(), key=lambda a: (-len(a["schools"]), a["name"]))
    for a in top:
        a["count"] = len(a["schools"])
        a["share"] = round(a["count"] / max(1, total) * 100)
    rows = [{"school": s["school"], "title": s["title"], "inv": s["invs"][-1], "pay_pages": s["pay_pages"],
             "open": auth.can_see(INVESTIGATIONS_DIR / s["invs"][-1]), "banks": sorted(s["banks"])} for s in schools.values()]
    rows.sort(key=lambda r: (-len(r["banks"]), r["school"]))
    # Ежедневный срез (offers.daily_loop, 05:00): что появилось со вчерашнего дня. Срез общий — показываем только видимые школы
    hist, fresh = offers.history(), []
    if len(hist) >= 2:
        prev = {(b, s) for b, ss in hist[-2]["banks"].items() for s in ss}
        fresh = sorted(f"{b} — {s}" for b, ss in hist[-1]["banks"].items() for s in ss if (b, s) not in prev and s in schools)
    return jsonify({"total": total, "with_pay": with_pay, "top": top, "schools": rows,
                    "updated": hist[-1]["at"] if hist else None, "prev": hist[-2]["date"] if len(hist) >= 2 else None, "fresh": fresh})


LIVE_STATUSES = ("starting", "checkin", "waiting", "live", "downloading")


def _activity(items: list[dict]) -> dict:
    """Что агент пишет прямо сейчас — для блока под кнопкой «Разведать»."""
    titles = {i["name"]: i["title"] or i["url"] for i in items}
    now = datetime.now().timestamp()
    recording, transcribing, night = [], [], 0
    for st_file in INVESTIGATIONS_DIR.glob("*/webinar*/state.json"):
        w = st_file.parent
        if not WEBINAR_DIR.match(w.name):
            continue
        inv = w.parent.name
        if inv not in titles:  # эфиры чужого пространства не показываем
            continue
        st = _read_json(st_file) or {}
        # Статус мог остаться «live» после перезапуска — живой эфир трогает файлы минимум раз в минуту
        fresh = max((p.stat().st_mtime for p in w.iterdir()), default=0) > now - 15 * 60
        if st.get("status") in LIVE_STATUSES and fresh:
            recording.append({"inv": inv, "rel": w.name, "title": titles.get(inv, inv),
                              "status": st["status"], "download": st.get("download") or "",
                              "started_at": st.get("started_at", "")})
        tr = _read_json(w / "transcript_state.json") or {}
        if tr.get("status") == "running":
            transcribing.append({"inv": inv, "rel": w.name, "title": titles.get(inv, inv),
                                 "progress": tr.get("progress", 0), "duration": tr.get("duration", 0)})
        elif st.get("night_transcribe"):
            night += 1
    upcoming = sorted((i for i in autowebinar._load() if i["status"] == "scheduled" and i.get("start_at")
                       and i["inv"] in titles),
                      key=lambda i: i["start_at"])
    nxt = upcoming[0] if upcoming else None
    return {
        "recording": sorted(recording, key=lambda r: r["started_at"]),
        "transcribing": transcribing,
        "night": night,
        "scheduled": len(upcoming),
        "next": {"inv": nxt["inv"], "title": titles.get(nxt["inv"], nxt["inv"]), "start_at": nxt["start_at"]} if nxt else None,
    }


@app.get("/api/investigations/<name>")
def get_investigation(name):
    d = _inv_dir(name)
    files = sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*") if p.is_file())
    return jsonify({
        **_short(d),
        "landing": _read_json(d / "landing" / "links.json"),
        "persona": _read_json(d / "persona.json"),
        "form": _read_json(d / "form" / "submit.json"),
        "telegram": {
            "state": _read_json(d / "telegram" / "state.json"),
            "messages": _read_jsonl(d / "telegram" / "messages.jsonl"),
        },
        "magnets": [
            {"dir": f"magnets/{m.name}", **(_read_json(m / "meta.json") or {"url": "", "pending": True}),
             "feed": _read_jsonl(m / "posts.jsonl")}  # посты канала — для ленты в панели
            for m in sorted((d / "magnets").iterdir()) if m.is_dir()
        ] if (d / "magnets").exists() else [],
        "webinars": _webinars(d),
        "scheduled": autowebinar.for_inv(name),
        "offers": _read_json(d / "offers.json") or [],
        "offer_pages": offers.pages(d),  # открытые страницы оплаты: цены, рассрочка, дедлайны, банки
        "banks": offers.banks(d),
        "miro": _read_json(d / "miro.json"),
        "miro_enabled": miro.enabled(),
        "emails": [
            {"dir": f"email/{m.name}", **(_read_json(m / "meta.json") or {})}
            for m in sorted((d / "email").iterdir()) if m.is_dir() and (m / "meta.json").exists()
        ] if (d / "email").exists() else [],
        "events": _read_jsonl(d / "events.jsonl"),
        "files": files,
    })


@app.get("/api/status")
def status():
    st = agent.tg.status()
    st["channels"] = len(agent.tg.channels)
    return jsonify({"telegram": st, "mail": agent.mail.status()})


@app.post("/api/investigations/<name>/start-bot")
def start_bot(name):
    from ..investigation import Investigation
    inv = Investigation(_inv_dir(name))
    try:
        agent.submit(agent.resume_bot(inv)).result(timeout=90)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.post("/api/investigations/<name>/webinar")
def start_webinar(name):
    from ..investigation import Investigation
    d = _inv_dir(name)
    url = (request.get_json(force=True).get("url") or "").strip()
    from ..magnets import is_payment
    if is_payment(url):
        return jsonify({"ok": False, "error": "Это ссылка на оплату — агент её не открывает"}), 400
    busy = [w for w in _webinars(d) if w.get("status") in ("starting", "checkin", "waiting", "live", "downloading")]
    if any(w.get("entry_url") == url for w in busy):
        return jsonify({"ok": False, "error": "Агент уже на этом вебинаре"}), 409
    inv = Investigation(d)
    agent.submit(agent.webinar(inv, url, rel=autowebinar._next_rel(inv)))  # каждый эфир — в свою папку
    return jsonify({"ok": True})


@app.get("/api/investigations/<name>/transcript")
def get_transcript(name):
    """Расшифровка абзацами по минуте: [{t: секунды, ts: "00:41:05", text}]"""
    p = _inv_dir(name) / _rel() / "transcript.txt"
    if not p.exists():
        return jsonify([])
    out = []
    for para in p.read_text(encoding="utf-8").split("\n\n"):
        m = re.match(r"\[(\d\d):(\d\d):(\d\d)\] (.*)", para, re.S)
        if m:
            h, mi, s = map(int, m.groups()[:3])
            out.append({"t": h * 3600 + mi * 60 + s, "ts": f"{h:02d}:{mi:02d}:{s:02d}", "text": m.group(4)})
    return jsonify(out)


@app.post("/api/investigations/<name>/autowebinar")
def manual_autowebinar(name):
    """Автовебинар по известной ссылке на ежедневные слоты: {"url": …, "slots": ["13:00", "19:00"], "repeat": 3}"""
    from ..investigation import Investigation
    body = request.get_json(force=True)
    slots = [s for s in body.get("slots", []) if re.match(r"^\d{1,2}:\d{2}$", s)]
    if not body.get("url") or not slots:
        return jsonify({"ok": False, "error": "Нужны url и slots"}), 400
    inv = Investigation(_inv_dir(name))
    fut = agent.submit(_schedule_manual(inv, body["url"], slots, int(body.get("repeat", 2))))
    return jsonify({"ok": True, "item": fut.result(timeout=30)})


async def _schedule_manual(inv, url, slots, repeat):
    return autowebinar.schedule_manual(inv, url, slots, repeat)  # внутри цикла агента (там живут задачи)


@app.post("/api/investigations/<name>/collect")
def recollect(name):
    """Собрать ссылку (лид-магнит или канал) заново — например, после сбоя."""
    import shutil
    from ..investigation import Investigation
    d = _inv_dir(name)
    url = (request.get_json(force=True).get("url") or "").strip()
    idx = d / "magnets.json"
    done = _read_json(idx, [])
    if url in done:
        done.remove(url)
        idx.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
    for m in (d / "magnets").glob("*/meta.json") if (d / "magnets").exists() else []:
        if (_read_json(m) or {}).get("url") == url:
            shutil.rmtree(m.parent)
    inv = Investigation(d)
    agent.loop.call_soon_threadsafe(agent.tg.collect_later, inv, url, "повторный сбор")
    return jsonify({"ok": True})


@app.post("/api/investigations/<name>/warmup")
def warmup(name):
    """Прогрев в основном канале автора: {url: t.me/канал/18067} — посты начиная с этого и дальше новые."""
    import asyncio
    from ..investigation import Investigation
    from ..telegram_agent import POST_URL
    d = _inv_dir(name)
    m = POST_URL.match((request.get_json(force=True).get("url") or "").strip())
    if not m:
        return jsonify({"error": "Нужна ссылка на пост вида t.me/канал/18067"}), 400
    url = f"https://t.me/{m.group(1)}"
    idx = d / "magnets.json"
    done = _read_json(idx, [])
    if url not in done:
        done.append(url)
        idx.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
    asyncio.run_coroutine_threadsafe(agent.tg.collect_channel(Investigation(d), url, len(done), source="прогрев",
                                                              from_id=int(m.group(2))), agent.loop)
    return jsonify({"ok": True, "channel": url, "from_id": int(m.group(2))})


@app.get("/api/investigations/<name>/chat")
def get_chat(name):
    """Чат эфира: [{ts, sec, author, text, staff}]"""
    return jsonify(_read_json(_inv_dir(name) / _rel() / "chat.json") or [])


@app.post("/api/investigations/<name>/transcribe")
def start_transcribe(name):
    """Сразу не расшифровываем: днём whisper мешает записи эфиров. Только постановка в ночную очередь (webinar.night_loop)."""
    d = _inv_dir(name)
    st_p = d / _rel() / "state.json"
    st = _read_json(st_p) or {}
    if (_read_json(d / _rel() / "transcript_state.json") or {}).get("status") == "running":
        return jsonify({"ok": False, "error": "Расшифровка уже идёт"}), 409
    st["night_transcribe"] = True
    st_p.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"ok": True})


@app.post("/api/investigations/<name>/miro")
def build_miro(name):
    """Собрать/обновить схему воронки на доске Miro (минуты 3–5: каждый элемент — отдельный запрос к API)."""
    if not miro.enabled():
        return jsonify({"ok": False, "error": "Miro не подключён: нет MIRO_TOKEN в .env"}), 400
    miro.build_async(_inv_dir(name))  # в фоне: панель видит «building» в miro.json
    return jsonify({"ok": True})


@app.get("/api/insights")
def get_insights():
    """Страница «Анализ»: последний отчёт (или выбранный ?id=), список отчётов, идёт ли сбор."""
    login = auth.current_login() or DEFAULT_OWNER
    ids = insights.reports(login)
    rid = request.args.get("id") or (ids[0] if ids else "")
    if rid and rid not in ids:
        abort(404)
    from .. import llm
    return jsonify({"running": insights.is_running(login), "has_key": bool(insights.api_key()), "provider": llm.provider(), "ids": ids,
                    "can_set_key": login == DEFAULT_OWNER, "report": insights.load(login, rid) if rid else None})


@app.get("/api/seo")
def get_seo():
    """SEO участника: темы, запросы из подсказок, сравнение направлений, взлетающие, план П1–П3."""
    login = auth.current_login() or DEFAULT_OWNER
    return jsonify({**seo.overview(login), "can_set_oko": False})


@app.post("/api/seo/collect")
def seo_collect():
    return jsonify({"ok": seo.start(auth.current_login() or DEFAULT_OWNER)})


@app.get("/api/creatives")
def get_creatives():
    """Креативы — рекламные блоки с vc.ru, Дзена, Mail.ru… (общие для всех участников)."""
    return jsonify(creatives.overview(request.args.get("only", "")))


@app.post("/api/creatives/run")
def run_creatives():
    agent.submit(creatives.run_once())
    return jsonify({"ok": True})


@app.get("/creatives/img/<path:fname>")
def creative_img(fname):
    return send_from_directory(creatives.IMG, fname)


@app.post("/api/seo/mine")
def seo_mine():
    return jsonify({"ok": seo.start_mine(auth.current_login() or DEFAULT_OWNER)})



@app.post("/api/seo/ai")
def seo_ai_run():
    from .. import seo_ai
    return jsonify({"ok": seo_ai.start(auth.current_login() or DEFAULT_OWNER)})


@app.get("/api/seo/ai/<rid>")
def seo_ai_get(rid):
    from .. import seo_ai
    return jsonify(seo_ai.load(auth.current_login() or DEFAULT_OWNER, rid if rid.replace("_", "").replace("-", "").isdigit() else None))


@app.post("/api/seo/seeds")
def seo_seeds():
    return jsonify({"ok": True, "seeds": seo.save_seeds(auth.current_login() or DEFAULT_OWNER,
                                                         request.get_json(force=True).get("text") or "")})


@app.post("/api/seo/status")
def seo_status():
    b = request.get_json(force=True)
    return jsonify({"ok": seo.set_status(auth.current_login() or DEFAULT_OWNER, b.get("id", ""), b.get("status", ""))})


@app.post("/api/insights/run")
def run_insights():
    login = auth.current_login() or DEFAULT_OWNER
    if not insights.is_running(login):
        threading.Thread(target=insights.run, args=(login,), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/api/insights/key")
def set_insights_key():
    """Ключ Claude из панели: только главный участник, обратно не отдаётся."""
    key = (request.get_json(force=True).get("key") or "").strip()
    if (auth.current_login() or DEFAULT_OWNER) != DEFAULT_OWNER:
        abort(403)
    if not (key.startswith("sk-ant-") or key.startswith("sk-or-")):
        return jsonify({"ok": False, "error": "Ключ начинается с sk-ant- (Claude) или sk-or-v1- (OpenRouter)"}), 400
    insights.save_key(key)
    return jsonify({"ok": True})


@app.post("/api/telegram/reconnect")
def tg_reconnect():
    agent.submit(agent.reconnect()).result(timeout=60)
    return jsonify({"telegram": agent.tg.status()})


@app.get("/files/<name>/<path:rel>")
def get_file(name, rel):
    return send_from_directory(_inv_dir(name), rel)


DRIVE_HTTP = os.getenv("SCOUT_DRIVE_HTTP", "http://127.0.0.1:8790")  # rclone serve http gdrive:Scout


@app.get("/video/<name>/<path:rel>")
def video(name, rel):
    """Видео эфира для плеера панели. Есть на сервере — отдаём файл; уже на Google Диске — тянем оттуда
    кусками (Range), так плеер перематывает по таймкодам, а на сервере ничего не хранится."""
    d = _inv_dir(name)
    target = (d / rel).resolve()
    if not str(target).startswith(str(d)) or ".." in rel:
        abort(404)
    if target.is_file():
        return send_file(target, conditional=True)
    from urllib.parse import quote
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError
    hdr = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
    try:
        up = urlopen(Request(f"{DRIVE_HTTP}/{quote(name)}/{quote(rel)}", headers=hdr), timeout=60)
    except HTTPError as e:
        abort(e.code if e.code in (404, 416) else 502)
    except Exception:
        abort(502)
    keep = {k: up.headers[k] for k in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified") if up.headers.get(k)}
    keep.setdefault("Accept-Ranges", "bytes")
    keep["X-Accel-Buffering"] = "no"  # nginx не копит видео у себя — сразу в плеер
    if request.args.get("dl"):
        keep["Content-Disposition"] = f"attachment; filename={name}_{Path(rel).name}"

    def stream():
        try:
            while chunk := up.read(256 * 1024):
                yield chunk
        finally:
            up.close()
    return Response(stream(), status=up.status, headers=keep, mimetype="video/mp4", direct_passthrough=True)


def _site_url(d: Path, rel: str) -> str:
    """Адрес страницы, с которой снят HTML — чтобы картинки и стили грузились с оригинала."""
    folder = (d / rel).parent
    meta = _read_json(folder / "meta.json") or _read_json(folder / "links.json") or {}
    return meta.get("final_url") or meta.get("url") or ""


@app.get("/download/<name>/<path:rel>")
def download(name, rel):
    d = _inv_dir(name)
    target = (d / rel).resolve()
    if not str(target).startswith(str(d)) or not target.is_file():
        abort(404)
    if target.name == "page.html":
        # Добавляем <base>, чтобы скачанный HTML открывался с картинками и стилями
        html = target.read_text(encoding="utf-8")
        site = _site_url(d, rel)
        if site and "<base " not in html[:5000].lower():
            html = re.sub(r"(<head[^>]*>)", lambda m: f'{m.group(1)}<base href="{site}">', html, count=1, flags=re.I)
        host = re.sub(r"[^\w.-]+", "_", urlparse(site).netloc or name)
        return Response(html, mimetype="text/html",
                        headers={"Content-Disposition": f"attachment; filename={host}.html"})
    return send_file(target, as_attachment=True)


@app.get("/download-zip/<name>")
def download_zip(name):
    d = _inv_dir(name)
    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as z:
        for p in d.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(d))
    return send_file(tmp.name, as_attachment=True, download_name=f"{name}.zip")


@app.post("/api/open")
def open_local():
    """Открыть папку или файл расследования в Windows (Проводник / программа по умолчанию)."""
    body = request.get_json(force=True)
    d = _inv_dir(body.get("name", ""))
    target = (d / body.get("path", "")).resolve()
    if not str(target).startswith(str(d)) or not target.exists():
        abort(404)
    os.startfile(target)  # noqa — панель только для Windows-локалки
    return jsonify({"ok": True})


@app.delete("/api/jobs/<job_id>")
def dismiss_job(job_id):
    jobs.pop(job_id, None)
    return jsonify({"ok": True})


@app.post("/api/run")
def run():
    body = request.get_json(force=True)
    url = (body.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return jsonify({"ok": False, "error": "Нужна ссылка, начинающаяся с http:// или https://"}), 400
    # Библиотека общая — не разбираем одну и ту же воронку дважды без подтверждения
    if not body.get("force"):
        from ..investigation import find_previous
        found = find_previous(url)
        prev = [p for p in found if auth.can_see(INVESTIGATIONS_DIR / p["name"])]
        if prev:
            return jsonify({"ok": False, "duplicate": prev}), 409
        if found and auth.current_login():
            # Эту воронку уже прошёл другой участник — даём её готовой, конкуренту вторую заявку не оставляем
            from ..investigation import link_copy
            link_copy(found[0]["name"], auth.current_name(), auth.current_login())
            return jsonify({"ok": True, "copied": found[0]["name"]})
    job_id = uuid.uuid4().hex[:8]
    jobs[job_id] = {"url": url, "status": "running", "started": datetime.now().isoformat(timespec="seconds"),
                    "error": "", "owner": auth.current_login()}
    future = agent.submit(agent.investigate(url, by=auth.current_name(), fresh_email=bool(body.get("fresh_email")),
                                            owner=auth.current_login()))
    future.add_done_callback(lambda f: _job_done(job_id, f))
    return jsonify({"ok": True, "id": job_id})


def _job_done(job_id: str, future):
    err = future.exception()
    if err is None:
        jobs.pop(job_id, None)
    else:
        jobs[job_id].update(status="error", error=str(err).splitlines()[0][:300] or type(err).__name__)


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def serve(port: int = 8765, open_browser: bool = True):
    global agent
    url = f"http://127.0.0.1:{port}"
    # Вторая копия подключилась бы к Telegram той же сессией — и Telegram оборвал бы обе
    if _port_busy(port):
        print(f"Панель уже запущена — открываю {url}")
        if open_browser:
            webbrowser.open(url)
        return
    if os.getenv("SCOUT_SERVER") == "1":
        # На сервере панель стоит за nginx с HTTPS: доверяем его заголовкам, куки — только по https
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
        app.config["SESSION_COOKIE_SECURE"] = True
        open_browser = False
    agent = Agent()
    print(f"Панель разведчика: {url}  (остановить — Ctrl+C)")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
