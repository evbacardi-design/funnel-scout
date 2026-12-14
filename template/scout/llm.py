"""Один вход к Claude для всех модулей (анализ воронок, SEO-разбор).

Ключ — из .env (ANTHROPIC_API_KEY или OPENROUTER_API_KEY) или из data/anthropic.key (вставляется в панели).
- sk-ant-…   → напрямую в API Anthropic (claude-opus-5-5)
- sk-or-v1-… → через OpenRouter (anthropic/claude-opus-5.5), хозяин: ключ с OpenRouter
"""
from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

from .config import DATA_DIR

log = logging.getLogger("scout.llm")

KEY_FILE = DATA_DIR / "anthropic.key"
MODEL = "claude-opus-5-5"
OPENROUTER_MODEL = "anthropic/claude-opus-5.5"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
PRICE_IN, PRICE_OUT = 4.0, 20.0  # $ за миллион токенов — оценка, если провайдер не сказал цену сам


def api_key() -> str:
    for var in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        if key := os.getenv(var, "").strip():
            return key
    return KEY_FILE.read_text(encoding="utf-8").strip() if KEY_FILE.exists() else ""


def save_key(key: str):
    KEY_FILE.write_text(key.strip(), encoding="utf-8")
    KEY_FILE.chmod(0o600)


def key_ok(key: str) -> bool:
    return key.startswith("sk-ant-") or key.startswith("sk-or-")


def provider(key: str | None = None) -> str:
    key = api_key() if key is None else key
    return "OpenRouter" if key.startswith("sk-or-") else "Anthropic" if key else ""


def ask(system: str, user: str, max_tokens: int = 32000, key: str | None = None) -> dict:
    """Один запрос. Ответ: {text, cut_off, cost_usd, tokens_in, tokens_out, provider} или {error}."""
    key = api_key() if key is None else key
    if not key:
        return {"error": "Нет ключа Claude — вставь его на странице «Анализ»"}
    if key.startswith("sk-or-"):
        return _openrouter(system, user, max_tokens, key)
    return _anthropic(system, user, max_tokens, key)


def _anthropic(system: str, user: str, max_tokens: int, key: str) -> dict:
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    try:
        with client.beta.messages.stream(
                model=MODEL, max_tokens=max_tokens, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                output_config={"effort": "high"}, system=system,
                messages=[{"role": "user", "content": user}]) as stream:
            msg = stream.get_final_message()
    except anthropic.AuthenticationError:
        return {"error": "Ключ Claude не подошёл — проверь его и вставь заново"}
    except anthropic.PermissionDeniedError:
        return {"error": "У ключа Claude нет доступа к этой модели"}
    except anthropic.RateLimitError:
        return {"error": "Лимит запросов Claude — попробуй позже"}
    except anthropic.APIStatusError as e:
        return {"error": f"Claude ответил ошибкой {e.status_code}: {e.message[:200]}"}
    except anthropic.APIConnectionError:
        return {"error": "Нет связи с Claude — попробуй позже"}
    if msg.stop_reason == "refusal":
        return {"error": "Claude отказался отвечать по этим данным"}
    text = "".join(b.text for b in msg.content if b.type == "text")
    cost = (msg.usage.input_tokens * PRICE_IN + msg.usage.output_tokens * PRICE_OUT) / 1e6
    return {"text": text, "cut_off": msg.stop_reason == "max_tokens", "cost_usd": round(cost, 2), "provider": "Anthropic",
            "tokens_in": msg.usage.input_tokens, "tokens_out": msg.usage.output_tokens}


def _openrouter(system: str, user: str, max_tokens: int, key: str) -> dict:
    body = {"model": OPENROUTER_MODEL, "max_tokens": max_tokens, "usage": {"include": True}, "reasoning": {"effort": "high"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    req = urllib.request.Request(OPENROUTER_URL, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "X-Title": "Scout"})
    try:
        with urllib.request.urlopen(req, timeout=1200) as r:
            d = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        if e.code == 401:
            return {"error": "Ключ OpenRouter не подошёл — проверь его и вставь заново"}
        if e.code == 402:
            return {"error": "На балансе OpenRouter не хватает денег — пополни на openrouter.ai/credits"}
        if e.code == 429:
            return {"error": "Лимит запросов OpenRouter — попробуй позже"}
        return {"error": f"OpenRouter ответил ошибкой {e.code}: {msg[:200]}"}
    except Exception as e:
        return {"error": f"Нет связи с OpenRouter — попробуй позже ({str(e)[:100]})"}
    if d.get("error"):
        return {"error": f"OpenRouter: {str(d['error'].get('message', d['error']))[:200]}"}
    ch = (d.get("choices") or [{}])[0]
    text = (ch.get("message") or {}).get("content") or ""
    if not text:
        return {"error": f"OpenRouter вернул пустой ответ ({ch.get('finish_reason')})"}
    u = d.get("usage") or {}
    tin, tout = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
    cost = u.get("cost") if u.get("cost") is not None else (tin * PRICE_IN + tout * PRICE_OUT) / 1e6
    return {"text": text, "cut_off": ch.get("finish_reason") == "length", "cost_usd": round(float(cost), 2),
            "provider": "OpenRouter", "tokens_in": tin, "tokens_out": tout}
