"""Разбор эфира без внешних сервисов: где начинается продажа, какие цены звучат, когда оживает чат.

По расшифровке (transcript.json) и чату (chat.json) → analysis.json в папке эфира:
- sales_start  — секунда, с которой в речи резко растёт плотность «продающих» слов
- prices       — все упоминания цен с таймкодами («27 тысяч рублей», «990 ₽», «скидка 20 000»)
- chat_bins    — сообщений в чате по 5 минут (видно реакцию зала на объявление цены, бонусы и т.п.)
Главы по смыслу и таблица тарифов — следующий шаг, через Claude.
"""
import json
import math
import re
from pathlib import Path

SALES_RX = re.compile(r"тариф|стоимост|\bцен[аеуы]\b|рубл|₽|оплат|рассрочк|скидк|предоплат|брониру|"
                      r"мест[ао]? (ограничен|осталось)|купить|покупк|\bпакет|курс[аеу]?\b|программ[аеуы]\b|"
                      r"бонус|дедлайн|только сегодня|предложени", re.I)
PRICE_RX = re.compile(r"(\d[\d\s]{0,7}(?:[.,]\d+)?)\s*(тысяч\w*|тыс\.?|₽|руб\w*)", re.I)
# «тысяч» — это деньги, только если рядом рубли или «денежное» слово; «тысяч просмотров» — не цена
MONEY_CTX = re.compile(r"рубл|₽|\bруб\b|стоит|стоимост|\bцен[аеуы]\b|скидк|бонус|оплат|рассрочк|тариф|"
                       r"предоплат|вложи|заплат|заработ|доход|выручк|чек", re.I)
NOT_MONEY = re.compile(r"^\s*\w*\s*(просмотр|подписчик|аудитор|лайк|репост|человек|участник|охват|раз\b|сообщен)", re.I)


def _fmt(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def analyze(webinar_dir: Path) -> dict:
    res: dict = {}
    tp = webinar_dir / "transcript.json"
    if tp.exists():
        segs = json.loads(tp.read_text(encoding="utf-8"))
        if segs:
            dur = segs[-1]["end"]
            bins = [0] * (int(dur // 60) + 1)
            for s in segs:
                bins[int(s["start"] // 60)] += len(SALES_RX.findall(s["text"]))
            win = [sum(bins[i:i + 5]) for i in range(len(bins))]  # «продающие» слова за 5 минут
            # Продажа — первое окно после первых 15% эфира, где плотность доходит до половины максимума
            # и держится (следующее окно тоже высокое): разовое «бонус» в начале не считается
            skip = int(len(bins) * 0.15)
            peak = max(win[skip:] or [0])
            start = None
            if peak >= 8:
                for i in range(skip, len(win) - 1):
                    if win[i] >= peak * 0.5 and win[i + 1] >= peak * 0.35:
                        start = i * 60
                        break
            res["duration"] = dur
            res["sales_curve"] = bins
            if start is not None:
                res["sales_start"] = start
                res["sales_start_ts"] = _fmt(start)
            prices, last = [], -999
            for s in segs:
                for m in PRICE_RX.finditer(s["text"]):
                    num = re.sub(r"\s", "", m.group(1))
                    if not num.strip("0,."):
                        continue
                    after = s["text"][m.end():m.end() + 25]
                    near = s["text"][max(0, m.start() - 40):m.end() + 25]
                    if NOT_MONEY.search(after):
                        continue
                    if m.group(2).lower().startswith(("тыс",)) and not MONEY_CTX.search(near):
                        continue
                    if s["start"] - last < 20 and prices and prices[-1]["text"] == s["text"]:
                        continue
                    prices.append({"t": round(s["start"]), "ts": _fmt(s["start"]), "price": f"{m.group(1).strip()} {m.group(2)}",
                                   "text": s["text"][:220]})
                    last = s["start"]
            res["prices"] = prices[:80]
    cp = webinar_dir / "chat.json"
    if cp.exists():
        chat = [m for m in json.loads(cp.read_text(encoding="utf-8")) if m.get("sec") is not None and m["sec"] >= -1800]
        if chat:
            first = min(m["sec"] for m in chat)
            n = math.ceil((max(m["sec"] for m in chat) - first + 1) / 300)
            bins = [0] * max(n, 1)
            for m in chat:
                bins[(m["sec"] - first) // 300] += 1
            res["chat_bins"] = {"from": first, "step": 300, "counts": bins}
            res["chat_total"] = len(chat)
    (webinar_dir / "analysis.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def live_start(webinar_dir: Path) -> str | None:
    """Когда началось видео эфира (нулевая секунда расшифровки): из событий комнаты или state.json."""
    st = json.loads((webinar_dir / "state.json").read_text(encoding="utf-8")) if (webinar_dir / "state.json").exists() else {}
    if st.get("live_at"):
        return st["live_at"]
    ev = webinar_dir / "events.jsonl"
    if ev.exists():
        for line in ev.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.search(r'\\?"starts_at\\?"\s*:\s*\\?"([0-9T:.\-]+Z?)', line)
            if m:
                from datetime import datetime
                return datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds")
    return None


def rebuild(webinar_dir: Path) -> dict:
    """Чат + разбор заново (после эфира, после расшифровки или вручную)."""
    from .chat import build
    n = build(webinar_dir, live_start(webinar_dir))
    res = analyze(webinar_dir)
    res["chat_total"] = res.get("chat_total", n)
    return res
