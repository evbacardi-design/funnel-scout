"""Вызов API панели со скрипта на сервере, без пароля: cookie сессии подписывается ключом панели (data/secret.key).

    python tools/api.py GET  /api/investigations
    python tools/api.py POST /api/investigations/<папка>/start-bot
    python tools/api.py POST /api/investigations/<папка>/warmup '{"url": "https://t.me/channel/123"}'
    python tools/api.py POST /api/run '{"url": "https://landing.example/", "force": true}'

Запускать от пользователя службы (ему доступен data/secret.key). Логин берётся из SCOUT_API_LOGIN (по умолчанию
SCOUT_DEFAULT_OWNER) — от его имени и в его пространстве выполняется запрос.
"""
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))  # пакет scout из корня проекта

import json
import os
import sys
import urllib.request

from flask import Flask
from flask.sessions import SecureCookieSessionInterface

from scout.web import auth

method, path = sys.argv[1].upper(), sys.argv[2]
body = sys.argv[3].encode() if len(sys.argv) > 3 else (b"{}" if method == "POST" else None)
login = os.getenv("SCOUT_API_LOGIN") or os.getenv("SCOUT_DEFAULT_OWNER", "admin")
name = auth.load_users().get(login, {}).get("name", login)

app = Flask("api")
app.secret_key = auth.secret_key()
cookie = SecureCookieSessionInterface().get_signing_serializer(app).dumps({"user": login, "name": name})
req = urllib.request.Request(f"http://127.0.0.1:8765{path}", method=method, data=body,
                             headers={"Cookie": "session=" + cookie, "Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=180) as r:
    out = r.read().decode()
try:
    print(json.dumps(json.loads(out), ensure_ascii=False, indent=2)[:20000])
except ValueError:
    print(out[:20000])
