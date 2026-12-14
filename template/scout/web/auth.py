"""Вход в панель для команды: у каждого свой логин. Пользователи — data/users.json.

Если пользователей нет (локальная разработка) — панель открыта без входа.
Добавить участника: python -m scout add-user <логин> "<Имя>"  → печатает пароль.
"""
import json
import secrets

from flask import Response, jsonify, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from ..config import DATA_DIR

USERS = DATA_DIR / "users.json"
SECRET = DATA_DIR / "secret.key"


def load_users() -> dict:
    return json.loads(USERS.read_text(encoding="utf-8")) if USERS.exists() else {}


def add_user(login: str, name: str, space: str = "") -> str:
    """space — чьё пространство открывает логин (командный вход в общий аккаунт)."""
    users = load_users()
    password = secrets.token_urlsafe(9)
    users[login] = {"name": name, "hash": generate_password_hash(password), **({"space": space} if space else {})}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USERS.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
    return password


def current_name() -> str:
    """Имя того, кто работает в панели (для «кто запустил разведку»)."""
    return session.get("name", "")


_users_cache: tuple[float, dict] = (0.0, {})


def current_login() -> str:
    """Пространство вошедшего: свой логин или общий аккаунт (space) командного логина — и для старых сессий,
    открытых до того, как логину назначили space."""
    global _users_cache
    user = session.get("user", "")
    try:
        mt = USERS.stat().st_mtime
        if mt != _users_cache[0]:
            _users_cache = (mt, load_users())
        return (_users_cache[1].get(user) or {}).get("space") or user
    except Exception:
        return user


def can_see(d) -> bool:
    """Разведка из пространства вошедшего участника. Без пользователей (локальная разработка) — всё видно."""
    from flask import g
    from ..investigation import owner_of, shared_with
    if not USERS.exists() or owner_of(d) == current_login():
        return True
    if "shared" not in g:  # один раз на запрос: список панели проверяет все разведки
        g.shared = shared_with(current_login())
    return d.name in g.shared


def secret_key() -> bytes:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not SECRET.exists():
        SECRET.write_bytes(secrets.token_bytes(32))
    return SECRET.read_bytes()


LOGIN_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Разведчик — вход</title>
<style>
:root{--bg:#f6f6f4;--panel:#fff;--text:#1d1d1b;--muted:#8a8a85;--line:#e8e8e4;--accent:#2f6fed;--err:#d64545}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--panel:#1d1d1b;--text:#ececea;--muted:#8d8d88;--line:#2c2c2a;--accent:#6d9bff;--err:#ff7272}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);
font:15px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif;padding:16px}
.wrap{width:100%;max-width:360px;display:grid;justify-items:center}
.knight{width:min(340px,84vw);height:auto;margin-bottom:-58px;position:relative;z-index:1;pointer-events:none;
-webkit-mask-image:linear-gradient(to bottom,#000 62%,transparent 96%);mask-image:linear-gradient(to bottom,#000 62%,transparent 96%)}
form{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:64px 28px 28px;width:100%;display:grid;gap:12px;
box-shadow:0 10px 30px rgba(0,0,0,.06)}
h1{font-size:19px;margin:0 0 6px;text-align:center}h1 span{color:var(--muted);font-weight:400}
input{padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--text);font:inherit}
button{padding:10px;border:0;border-radius:10px;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer}
.err{color:var(--err);font-size:13px;min-height:18px}
</style></head><body><div class="wrap">
<img class="knight" src="/knight.png" alt="">
<form method="post" action="/login">
<h1>Разведчик <span>воронок</span></h1>
<input name="login" placeholder="Логин" autocomplete="username" required autofocus>
<input name="password" type="password" placeholder="Пароль" autocomplete="current-password" required>
<div class="err">{err}</div><button>Войти</button></form></div></body></html>"""


def setup(app):
    app.secret_key = secret_key()
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30)

    @app.before_request
    def require_login():
        if not USERS.exists() or request.path in ("/login", "/logout", "/knight.png", "/privacy") or session.get("user"):
            return None
        if request.path.startswith(("/api/", "/files/", "/download")):
            return jsonify({"ok": False, "error": "Нужно войти"}), 401
        return redirect("/login")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        err = ""
        if request.method == "POST":
            users = load_users()
            u = users.get(request.form.get("login", "").strip().lower())
            if u and check_password_hash(u["hash"], request.form.get("password", "")):
                session.permanent = True
                login_ = request.form["login"].strip().lower()
                # Командные логины (например, team1–3 → пространство team): входят под своим паролем, а разведки, очередь,
                # анализ и SEO — общего аккаунта. В «кто запустил» пишется своё имя
                session.update(user=u.get("space") or login_, name=u["name"], member=login_)
                return redirect("/")
            err = "Неверный логин или пароль"
        return Response(LOGIN_HTML.replace("{err}", err), mimetype="text/html")

    @app.get("/knight.png")
    def knight():
        from flask import send_from_directory
        from pathlib import Path
        return send_from_directory(Path(__file__).parent, "knight.png", max_age=86400)

    @app.get("/privacy")
    def privacy():
        # Публичная страница для экрана согласия Google (OAuth-приложение Scout для выгрузки на Диск)
        return Response("""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Scout — конфиденциальность</title>
<style>body{max-width:720px;margin:40px auto;padding:0 16px;font:16px/1.6 -apple-system,"Segoe UI",Roboto,sans-serif}</style>
</head><body><h1>Scout — политика конфиденциальности</h1>
<p>Scout — внутренний инструмент небольшой команды для исследования маркетинговых воронок.</p>
<p>Доступ к Google Диску используется только для того, чтобы сохранять в папку Scout файлы, которые создаёт сам
инструмент (записи, расшифровки, материалы исследований). Приложение не читает и не изменяет другие файлы Диска
и не передаёт данные третьим лицам.</p>
<p>Отозвать доступ можно в любой момент в настройках аккаунта Google: myaccount.google.com/permissions.</p>
</body></html>""", mimetype="text/html")

    @app.get("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    @app.get("/api/me")
    def me():
        return jsonify({"name": current_name(), "auth": USERS.exists()})
