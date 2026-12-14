"""Отправка формы на лендинге от имени агента и проход по цепочке до бота."""
import asyncio
import re

from playwright.async_api import Frame, Locator, Page, async_playwright

from .config import HEADLESS
from .investigation import Investigation
from .landing import DESKTOP, FINAL_TYPES, classify, parse_telegram
from .persona import Persona

DESCRIBE_JS = """
f => [...f.querySelectorAll('input, textarea, select')].map((el, i) => {
  const group = el.closest('.t-input-group, .form-group, .field');
  return {
    i, tag: el.tagName.toLowerCase(), type: (el.type || '').toLowerCase(), name: el.name || '',
    ph: el.placeholder || '',
    title: (group?.querySelector('.t-input-title, label, legend')?.innerText || '').trim(),
    option: (el.closest('label')?.innerText || el.value || '').trim(),
    visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
    options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()) : [],
  };
})
"""

SCORE_JS = """
f => (f.querySelector('input[type=email], input[name*=mail i]') ? 2 : 0)
   + (f.querySelector('input[type=tel]') ? 1 : 0)
   + (f.querySelector('input[type=text]') ? 0.5 : 0)
"""


# Какая цена ближе всего к форме (или к кнопке, которая открывает попап с формой).
# На лендингах с тарифами «Бесплатно / 990 ₽» формы одинаковые — различает только соседняя цена.
NEAREST_PRICE_JS = r"""el => {
  let anchors = [];
  const hook = el.closest('[data-tooltip-hook]')?.dataset.tooltipHook;
  if (el.offsetWidth || el.offsetHeight) anchors.push(el);
  else if (hook) anchors = [...document.querySelectorAll(`a[href="${hook}"]`)].filter(a => a.offsetWidth);
  if (!anchors.length) return null;
  const labels = [...document.querySelectorAll('body *')].filter(e => e.children.length === 0 && e.offsetWidth
    && !e.closest('[data-tooltip-hook]') && /бесплат|\d[\d\s]*(₽|руб)/i.test(e.textContent || ''));
  const mid = e => { const r = e.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; };
  let best = null;
  for (const a of anchors) { const [ax, ay] = mid(a);
    for (const l of labels) { const [lx, ly] = mid(l); const d = Math.hypot(lx - ax, ly - ay);
      if (!best || d < best.d) best = { d, text: l.textContent.trim().slice(0, 60) }; } }
  return best && best.d < 900 ? best.text : null;
}"""


def _price_score(label: str | None) -> float:
    if not label:
        return 0
    # «от 150 000 руб./мес.» — обещание дохода, а не цена тарифа
    if re.search(r"/\s*мес|в месяц|доход|зарабат|зарплат|выручк", label, re.I):
        return 0
    # «Всё из бесплатного, плюс:» — это описание платного тарифа
    if re.search(r"(из|кроме|чем в)\s+бесплатн|\bплюс\b", label, re.I):
        return -3
    if re.search(r"бесплат|\b0\s*(₽|руб)", label, re.I):
        return 3      # бесплатный тариф — его и проходим
    return -3         # рядом цена — платный тариф, иначе создадим заказ на агента


# Кнопки, которые открывают окно с формой: одинаковые формы GetCourse в двух окнах, и только кнопка говорит, куда
# поведёт заявка (школа-R: «Telegram» → #popup:embedcode, «MAX» → #popup:embedcode1; агент взял MAX)
OPENER_JS = r"""el => {
  const hook = el.closest('[data-tooltip-hook]')?.dataset.tooltipHook;
  const succ = (el.closest('form')?.getAttribute('data-success-url') || el.getAttribute?.('data-success-url') || '');
  if (!hook) return succ;
  return succ + ' ' + [...document.querySelectorAll(`a[href="${hook}"]`)].map(a => [a.innerText, a.getAttribute('aria-label'),
    a.getAttribute('title'), ...[...a.querySelectorAll('img')].map(i => (i.alt || '') + ' ' + (i.src || ''))].join(' ')).join(' ');
}"""
TG_OPENER = re.compile(r"telegram|телеграм|t\.me|tg:|\btg\b", re.I)
OTHER_OPENER = re.compile(r"\bmax\b|(?<![а-яё])макс(?![а-яё])|max\.ru|vk\.(com|me)|вконтакте|(?<![а-яё])вк(?![а-яё])|whatsapp|ватсап|viber", re.I)


def _opener_score(text: str) -> float:
    """Окно открывает кнопка «Telegram» — берём эту форму, «MAX / ВК» — в последнюю очередь (нам нужен Telegram-бот)."""
    if TG_OPENER.search(text or ""):
        return 4
    if OTHER_OPENER.search(text or ""):
        return -4
    return 0


async def _rank_forms(page: Page) -> list[tuple[Frame, Locator, float, str | None]]:
    """Формы заявки (в странице и во фреймах-виджетах GetCourse), лучшие первыми."""
    out = []
    for frame in page.frames:
        try:
            forms = frame.locator("form")
            for i in range(await forms.count()):
                form = forms.nth(i)
                score = await form.evaluate(SCORE_JS)
                if score < 1:
                    continue  # нет ни email, ни телефона — это не заявка (поиск, подписка на сайте и т.п.)
                handle = await form.element_handle() if frame == page.main_frame else await frame.frame_element()
                label = await page.evaluate(NEAREST_PRICE_JS, handle)
                try:
                    opener = await page.evaluate(OPENER_JS, handle)
                except Exception:
                    opener = ""
                out.append((frame, form, score + _price_score(label) + _opener_score(opener), label))
        except Exception:
            continue  # фрейм перезагрузился, пока мы его читали
    return sorted(out, key=lambda x: -x[2])


async def _pick_form(page: Page, skip: int = 0) -> tuple[Frame, Locator] | tuple[None, None]:
    ranked = await _rank_forms(page)
    if len(ranked) <= skip:
        return None, None
    frame, form, _, _ = ranked[skip]
    return frame, form


async def _tap(loc: Locator):
    """Клик по вспомогательной кнопке (открыть попап, список). Анимированная кнопка Tilda «не стабильна» —
    Playwright ждал бы её 30 с и ронял всю заявку (школа-U) — жмём прямо из кода страницы."""
    try:
        await loc.click(timeout=5000)
    except Exception:
        await loc.evaluate("el => el.click()")


async def _reveal(page: Page, form: Locator, frame: Frame | None = None):
    """Tilda прячет форму в попап — открываем его кнопкой, как сделал бы человек.
    Если форма во фрейме (виджет GetCourse), прячется сам фрейм — смотрим на него."""
    target = form
    if frame and frame != page.main_frame:
        el = await frame.frame_element()
        if await el.is_visible():
            return
        hook = await el.evaluate("f => f.closest('[data-tooltip-hook]')?.dataset.tooltipHook || ''")
    else:
        if await target.is_visible():
            return
        hook = await form.evaluate("f => f.closest('[data-tooltip-hook]')?.dataset.tooltipHook || ''")
    if hook:
        buttons = page.locator(f'a[href="{hook}"]')
        for i in range(await buttons.count()):
            if await buttons.nth(i).is_visible():
                await _tap(buttons.nth(i))
                await page.wait_for_timeout(1500)
                return

    # Своё модальное окно (не Tilda): жмём кнопки призыва на странице, пока форма не станет видимой.
    # Только кнопки, которые никуда не уводят (button, ссылки «#…» и javascript:)
    async def shown() -> bool:
        el = await frame.frame_element() if frame and frame != page.main_frame else form
        return await el.is_visible()

    ctas = page.locator("button:visible, a:visible, [role=button]:visible").filter(has_text=CTA_TEXT)
    for i in range(min(await ctas.count(), 8)):
        b = ctas.nth(i)
        try:
            href = (await b.get_attribute("href")) or ""
            if href and not href.startswith(("#", "javascript")):
                continue
            await b.click(timeout=4000)
            await page.wait_for_timeout(1500)
            if await shown():
                return
            await page.keyboard.press("Escape")  # открылось не то — закрываем
        except Exception:
            continue


async def open_lazy_form(page: Page) -> bool:
    """Формы нет в странице вовсе: её (виджет GetCourse и т.п.) вставляет кнопка «Участвовать», открывая окно.
    Жмём кнопки призыва, которые никуда не уводят, пока не появится форма с email/телефоном."""
    ctas = page.locator("button:visible, a:visible, [role=button]:visible").filter(has_text=CTA_TEXT)
    for i in range(min(await ctas.count(), 8)):
        b = ctas.nth(i)
        try:
            href = (await b.get_attribute("href")) or ""
            if href and not href.startswith(("#", "javascript")):
                continue
            await b.click(timeout=4000)
            for _ in range(8):  # виджет во фрейме грузится не сразу
                await page.wait_for_timeout(1000)
                if await _rank_forms(page):
                    return True
            await page.keyboard.press("Escape")
        except Exception:
            continue
    return False


# Ссылки «к боту» через сайт школы (не прямые t.me): …/bot, …/tg, …/telegram, GetCourse /opentelegram/…
# Последний кусок адреса — «bot» как слово: /bot, /bot_cryptosphere, /kripta-bot, /tgbot (школа-P: кнопки-
# картинки без текста ведут на школа-T/bot_cryptosphere; школа-Z — /tlgrm (class tg-btn); рядом bot_max и vkbot_… — их отсекает OTHER_MESSENGER)
BOT_HOP = re.compile(r"/(?:[\w-]*[_-])?(bot|tgbot|tg|tlg|tlgrm|tgrm|tgram|telegram|telegram_bot|tg_bot)(?:[_-][\w-]*)?/?(\?|#|$)|/opentelegram/", re.I)
BOT_TEXT = re.compile(r"подключ\w*\s+бот|перейти\s+в\s+(бот|telegram|телеграм)|в\s+телеграм|telegram", re.I)
OTHER_MESSENGER = re.compile(r"bot_max|max\.ru|/max\b|vkbot|vk\.(com|me)|whatsapp|wa\.me|viber", re.I)

SUBMIT_TEXT = re.compile(r"отправ|зарегистр|регистрац|участ|получить|записат|забрать|хочу|далее|продолж|войти|подписат", re.I)
# Форма отправилась и ответила на месте, без перехода
THANKS_RX = re.compile(r"спасибо|форма отправлена|заявка (принята|отправлена)|вы (успешно )?зарегистрирован|"
                       r"регистрация (прошла|завершена)|проверьте (почту|e-?mail)|мы (свяжемся|отправили)", re.I)
# Кнопки на лендинге, открывающие окно с формой
CTA_TEXT = re.compile(r"зарегистр|участ|записат|получить|забрать|хочу|занять место|принять участие|бесплатн|"
                      r"регистрац|попасть|присоедин|start|join", re.I)


DISMISS_JS = r"""() => {
  // Баннеры cookie / согласий перекрывают кнопки — жмём в них «ОК / Принять / Согласен»
  const ok = /^(ok|ок|окей|принять|принимаю|согласен|согласна|хорошо|понятно|accept|accept all|got it|allow|разрешить|закрыть)$/i;
  let n = 0;
  for (const b of document.querySelectorAll('button, a, [role=button], .t-btn, input[type=button]')) {
    if (!b.offsetWidth || !ok.test((b.innerText || b.value || '').trim())) continue;
    let box = b, hit = false;
    for (let i = 0; i < 5 && box; i++, box = box.parentElement)
      if (/cookie|куки|персональн|согласие|privacy/i.test(box.innerText || '')) { hit = true; break; }
    if (hit) { b.click(); n++; }
  }
  return n;
}"""


async def _dismiss_overlays(page: Page):
    for fr in page.frames:
        try:
            await fr.evaluate(DISMISS_JS)
        except Exception:
            pass
    await page.wait_for_timeout(500)


async def _click_submit(page: Page, submit: Locator):
    """Обычный клик (Playwright проверит, что кнопку ничего не перекрывает); перекрыта — убираем баннеры и
    пробуем снова; не вышло — жмём кнопку напрямую из кода страницы."""
    try:  # прокрутка — только помощь: не успела (сервер занят эфирами, кнопка в окне поверх) — жмём всё равно
        await submit.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass
    await page.wait_for_timeout(1500)
    await _dismiss_overlays(page)  # баннеры часто появляются с задержкой или при прокрутке к форме
    try:
        await submit.click(timeout=5000)
        return
    except Exception:
        pass
    await _dismiss_overlays(page)
    try:
        await submit.click(timeout=5000)
    except Exception:
        await submit.evaluate("el => el.click()")


MESSENGER_TG = re.compile(r"(продолжить|получить|перейти|зарегистрир\w*|зайти|войти)\s+(в|через)\s+(telegram|телеграм)", re.I)


async def _messenger_button(frame: Page | Frame) -> Locator | None:
    """Кнопка «Продолжить в Telegram» рядом с формой (вместо обычной отправки), если она есть."""
    btns = frame.locator("button:visible, [role=button]:visible, .gc-msg-btn--tg:visible").filter(has_text=MESSENGER_TG)
    try:
        return btns.first if await btns.count() else None
    except Exception:
        return None


async def _submit_button(form: Locator) -> Locator:
    """Кнопка отправки. Порядок важен: в форме бывают другие кнопки раньше по коду —
    например, выбор страны у телефона (флажок «Россия +7»), и её нельзя принять за «Отправить»."""
    for sel in ("button[type=submit]", "input[type=submit]", ".t-submit"):
        loc = form.locator(sel)
        for i in range(await loc.count()):
            if await loc.nth(i).is_visible():
                return loc.nth(i)
    # Кнопка-ссылка конструктора: <a class="ez-button">Регистрация</a> (школа-N: <button> в форме нет вовсе)
    buttons = form.locator("button, a.btn, [role=button], a[class*=button], a[class*=btn], [class*=submit]")
    for i in range(await buttons.count()):
        b = buttons.nth(i)
        if await b.is_visible() and SUBMIT_TEXT.search(await b.inner_text() or ""):
            return b
    return form.locator("button").last


async def _fill_phone(page: Page | Frame, form: Locator, loc: Locator, phone: str):
    """Tilda выбирает страну по IP — переключаем её на страну номера агента.
    Остальные поля: если код страны уже стоит в поле/маске — вводим номер без него, иначе целиком с +."""
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    national = digits[1:] if len(digits) == 11 and digits[0] == "7" else digits

    select = form.locator(".t-input-phonemask__select")
    if await select.count() and await select.first.is_visible():
        await _tap(select.first)
        await page.wait_for_timeout(500)
        opts = await page.evaluate("""() => [...document.querySelectorAll('.t-input-phonemask__options-item')]
            .filter(e => e.offsetWidth).map(e => ({ iso: e.dataset.phonemaskCountryCode,
                                                    code: (e.dataset.phonemaskCode || '').replace(/\\D/g, '') }))""")
        matches = [o for o in opts if o["code"] and digits.startswith(o["code"])]
        if matches:
            longest = max(len(o["code"]) for o in matches)
            matches = [o for o in matches if len(o["code"]) == longest]
            # +7: Казахстан — номера на +77, остальное Россия
            want = "kz" if digits.startswith("77") else "ru"
            best = next((o for o in matches if o["iso"] == want), matches[0])
            await _tap(page.locator(f'.t-input-phonemask__options-item[data-phonemask-country-code="{best["iso"]}"]:visible').first)
            national = digits[longest:]
        else:
            await loc.press("Escape")
        await loc.focus()
        await loc.press_sequentially(national, delay=60)
        return
    await loc.focus()  # не click: поле может частично перекрывать шапка сайта, а печатаем всё равно в фокус
    value = await loc.input_value()
    placeholder = await loc.get_attribute("placeholder") or ""
    # Код страны, который уже стоит в поле или в маске. Наш — дописываем номер без кода. ЧУЖОЙ (Bizon по IP сервера
    # ставит +972: «+972 9775…» → «Поле заполнено неверно», агент 6 ч простоял у входа на лекцию) — стираем и вводим
    # номер целиком с «+»: intl-tel-input сам переключит страну. Повторный ввод тоже стирает старое («+7900…7900…»)
    vcode = re.fullmatch(r"\s*\+(\d{1,3})\s*", value or "")
    if value and not (vcode and digits.startswith(vcode.group(1))):
        await loc.fill("")  # чужой код страны или старый номер
        vcode = None
    code = vcode or re.match(r"\s*\+(\d{1,3})", placeholder)
    own = bool(code) and digits.startswith(code.group(1))
    await loc.press_sequentially(digits[len(code.group(1)):] if own else "+" + digits, delay=60)


EXTRA_ANSWERS = [  # (подпись поля, варианты ответа) — первое совпадение
    (r"промо|promo|купон|coupon|captcha|капч|код", []),  # необязательное/проверяемое — пустым
    (r"сайт|site|url|ссылк|домен", ["https://flowerbox-msk.ru", "https://smartdecor.ru", "https://zubnaya-feya.ru"]),
    (r"компан|company|организац|бренд|проект", ["ФлауэрБокс", "СмартДекор", "Студия Зубная фея"]),
    (r"город|city|регион", ["Москва", "Санкт-Петербург", "Казань"]),
    (r"должност|position|роль|role", ["Маркетолог", "Руководитель отдела маркетинга", "Владелец бизнеса"]),
    (r"ниш|сфер|отрасл|деятельност|бизнес|industry", ["Цветы и подарки", "Товары для дома", "Стоматология"]),
    (r"возраст|age|лет", ["29", "34", "41"]),
    (r"фамил|surname|last", ["Смирнова"]),
    (r"доход|выручк|оборот|бюджет|revenue", ["до 1 млн ₽ в месяц", "1–3 млн ₽ в месяц"]),
    (r"сотрудник|команд|штат|employees", ["5", "12", "30"]),
    (r"инст|instagram|vk|вк", ["@anna_smirnova_mkt"]),
    (r"вопрос|комментар|сообщен|запрос|question|comment|message|цел|задач", ["Хочу разобраться в теме и применить у себя"]),
]
EXTRA_DEFAULT = ["Хочу разобраться в теме"]


async def _fill(page: Page | Frame, form: Locator, persona: Persona) -> dict:
    fields = await form.evaluate(DESCRIBE_JS)
    els = form.locator("input, textarea, select")
    filled, radio_groups = {}, {}

    for f in fields:
        key = f"{f['name']} {f['ph']} {f['title']}".lower()
        loc = els.nth(f["i"])
        t = f["type"]
        if t in ("hidden", "submit", "button") or f["name"].startswith("form-spec"):
            continue  # служебные поля и ловушки для ботов — не трогаем
        # Ловушки для ботов (школа-A: data-antibot-protected, поля _hp_v / _hp_i — вне экрана, прозрачные, tabindex=-1).
        # Агент вписал в _hp_v «Хочу разобраться в теме» — форма приняла его за бота: переход на «спасибо» с пустым cid={ID},
        # ни бота, ни писем. Такие поля всегда оставляем пустыми
        if re.search(r"(^|[_-])hp([_-]|$)|honeypot|bot_?trap|antibot|^_+[a-z]{0,3}$", f["name"] or "", re.I):
            continue
        if t not in ("checkbox", "radio") and f["tag"] != "select":
            try:
                trap = await loc.evaluate("""el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                    return el.getAttribute('aria-hidden') === 'true' || el.tabIndex < 0 || +s.opacity === 0
                        || r.right < 0 || r.left < -1000 || r.width <= 2 || r.height <= 2; }""")
            except Exception:
                trap = False
            if trap:
                continue
        if t == "radio":
            radio_groups.setdefault(f["name"], {"title": f["title"] or f["name"], "items": []})["items"].append(f)
            continue
        if t == "checkbox":
            await loc.evaluate("el => { if (!el.checked) el.click(); }")  # согласия
            filled[f["title"] or f["option"][:60] or f["name"]] = "✓"
            continue
        if f["tag"] == "select":
            # Варианты читаем сейчас, а не из снимка формы: список времени перестраивается после выбора даты
            # (школа-U) — старый вариант там уже не найти
            live = await loc.evaluate("s => [...s.options].map(o => o.text.trim())")
            opts = [o for o in live[1:] if o] or live
            if opts:
                answer = persona.pick("form", f["title"] or f["name"], opts)
                try:
                    await loc.select_option(label=answer, timeout=5000)
                except Exception:
                    await loc.select_option(index=live.index(answer), timeout=5000, force=True)
                filled[f["title"] or f["name"]] = answer
            continue
        if not f["visible"]:
            continue
        # Поле только для чтения (вход на эфир школа-B: почта и телефон уже вписаны школой) — fill ждал бы 30 с
        # и ронял весь вход в комнату. Оставляем как есть
        try:
            editable = await loc.is_editable(timeout=2000)
        except Exception:
            editable = False
        if not editable:
            filled[f["title"] or f["name"] or f["ph"]] = "(заполнено школой)"
            continue

        value = None
        if t == "email" or "mail" in key or "почт" in key or re.search(r"эл\.?\s*адрес|электронн", key):
            value = persona.data["email"]
        elif t == "tel" or "phone" in key or "телефон" in key:
            await _fill_phone(page, form, loc, persona.data["phone"])
            filled[f["title"] or "Телефон"] = persona.data["phone"]
            continue
        elif any(w in key for w in ("telegram", "телеграм", "ник", "tg")):
            value = f"@{persona.data['telegram']}" if persona.data["telegram"] else None
        elif any(w in key for w in ("name", "имя", "фио")) and not any(w in key for w in ("company", "компан")):
            value = persona.data["name"]
        elif t in ("text", "url", "number", "") or f["tag"] == "textarea":
            # Незнакомое поле («Компания», «Сайт компании», «Город»…) — правдоподобный случайный ответ,
            # иначе обязательное поле роняет заявку (школа-C). Ответ пишется в persona.json
            opts = next((v for k, v in EXTRA_ANSWERS if re.search(k, key, re.I)), None)
            if opts is None and t == "number":
                opts = ["3", "5", "10"]
            if opts is None:
                opts = EXTRA_DEFAULT
            value = persona.pick("form", f["title"] or f["ph"] or f["name"], opts) if opts else None
        if value:
            await loc.fill(value)
            filled[f["title"] or f["name"] or f["ph"]] = value

    # Вопросы с вариантами — случайный ответ (так задумано: смотрим разные ветки воронки)
    for name, g in radio_groups.items():
        options = [it["option"] for it in g["items"]]
        answer = persona.pick("form", g["title"], options)
        idx = options.index(answer)
        await els.nth(g["items"][idx]["i"]).evaluate("el => el.click()")
        filled[g["title"]] = answer
    return filled


async def _submit_once(url: str, inv: Investigation, persona: Persona, name: str, skip: int) -> dict:
    """name — папка в разведке: "form" для заявки с лендинга, "webinar/checkin" для входа на эфир."""
    out = inv.dir(name)
    chain: list[str] = []
    armed = False
    done = asyncio.Event()

    def note(u: str):
        if armed and u and (not chain or u != chain[-1]) and not u.startswith(("about:", "data:", "chrome-error:")):
            chain.append(u)
            if classify(u, url) in FINAL_TYPES or u.startswith("tg:"):
                done.set()

    def watch(pg: Page):
        pg.on("request", lambda r: r.is_navigation_request() and (r.frame == pg.main_frame or TG_ANY.search(r.url))
              and note(r.url))
        pg.on("framenavigated", lambda fr: fr == pg.main_frame and note(fr.url))

    result = {"ok": False, "url": url, "filled": {}, "chain": [], "error": ""}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        ctx = await browser.new_context(**DESKTOP, locale="ru-RU")
        ctx.on("page", watch)  # успех может открыться в новой вкладке

        async def gc_answer(r):  # ответ виджета GetCourse на заявку: «Forbidden» — школа заблокировала почту агента
            if "block-public/process" in r.url:
                try:
                    if '"message":"Forbidden"' in (await r.text()):
                        result["gc_forbidden"] = True
                except Exception:
                    pass
        ctx.on("response", lambda r: asyncio.ensure_future(gc_answer(r)))
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass

        await _dismiss_overlays(page)  # cookie-баннер, закрывающий форму
        ranked = await _rank_forms(page)
        if not ranked and await open_lazy_form(page):
            ranked = await _rank_forms(page)
            result["lazy"] = True  # форма появилась только после кнопки на лендинге
        result["forms_total"] = len(ranked)
        if len(ranked) <= skip:
            result["error"] = "На странице нет формы с email/телефоном"
            await browser.close()
            return result
        frame, form, _, result["price_label"] = ranked[skip]
        # Вход на эфир не бывает за деньги: форма рядом с ценой на «странице эфира» — это продажа. Отправка создаст
        # заказ на агента (школа-S: школа-S/sok2026 → «Заказ №6636 принят»)
        if "checkin" in name and _price_score(result["price_label"]) < 0:
            result["error"] = f"Рядом с формой цена ({result['price_label']}) — это продажа, а не вход на эфир. Не отправляю"
            await browser.close()
            return result
        if frame != page.main_frame:
            result["frame"] = frame.url  # форма во фрейме — например, виджет GetCourse

        await _reveal(page, form, frame)
        # Форма так и не показалась — её попап ничем на странице не открывается (школа-P: две формы,
        # «Занять место» открывает #popup, а выбранная лежала в #popup:embedcode1 без кнопки). Берём следующую
        for alt_frame, alt_form, _, alt_label in ranked[skip + 1:]:
            el = await frame.frame_element() if frame != page.main_frame else form
            if await el.is_visible():
                break
            await page.keyboard.press("Escape")
            frame, form, result["price_label"] = alt_frame, alt_form, alt_label
            result["frame"] = frame.url if frame != page.main_frame else None
            await _reveal(page, form, frame)
        # Окно на CSS:target (школа-A: форма в #kz6-popup, открывается сменой адреса на #kz6-popup) — кнопка
        # «Зарегистрироваться» ведёт на якорь, а _reveal окно не открыл: поля невидимы, агент отметил только галочку
        try:
            if frame == page.main_frame and not await form.is_visible():
                anchor = await form.evaluate("""f => { for (let e = f.parentElement; e; e = e.parentElement)
                    if (e.id && document.querySelector('a[href="#' + CSS.escape(e.id) + '"]')) return e.id; return ''; }""")
                if anchor:
                    await page.evaluate("id => { location.hash = id; }", anchor)
                    await page.wait_for_timeout(1500)
        except Exception:
            pass
        result["filled"] = await _fill(frame, form, persona)
        await page.screenshot(path=out / "filled.png")

        armed = True
        # «Выберите, где получить доступ: Продолжить в Telegram / MAX / ВК» — кнопки выбора мессенджера
        # поверх «Зарегистрироваться» (школа-P: Salebot → бот с личной меткой). Выбираем Telegram
        if tg_btn := await _messenger_button(frame):
            result["messenger_choice"] = (await tg_btn.inner_text()).strip()[:60]
            await _click_submit(page, tg_btn)
        else:
            submit = await _submit_button(form)
            await _click_submit(page, submit)
        try:
            await asyncio.wait_for(done.wait(), timeout=25)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(2)
        try:
            await ctx.pages[-1].screenshot(path=out / "after.png")
        except Exception:
            pass

        if not done.is_set():
            # Перехода в бота не было — ищем ссылку на бота на странице после заявки.
            # Прямая t.me/…bot — берём сразу. Иначе «/bot», «/tg», «opentelegram», кнопка «подключить бота» —
            # это страницы школы, которые выдают ЛИЧНУЮ ссылку только залогиненному (после заявки мы залогинены),
            # поэтому идём по ним в этом же браузере.
            direct, via = [], []
            for pg in ctx.pages:
                for fr in pg.frames:
                    try:
                        links = await fr.eval_on_selector_all(
                            "a[href]", "els => els.map(e => [e.href, (e.innerText || e.title || '').trim()])")
                    except Exception:
                        continue
                    for h, text in links:
                        if classify(h, url) == "telegram" and parse_telegram(h).get("is_bot"):
                            direct.append(h)
                        elif h.startswith("http") and (BOT_HOP.search(h) or BOT_TEXT.search(text)) \
                                and not OTHER_MESSENGER.search(h + " " + text):
                            via.append(h)
            if direct:
                chain.append(direct[0])
                done.set()
            for h in dict.fromkeys(via):
                if done.is_set():
                    break
                hop = await ctx.new_page()
                try:
                    await hop.goto(h, wait_until="domcontentloaded", timeout=30_000)
                except Exception:
                    pass  # уход на tg:// обрывает загрузку — адрес уже записан
                try:
                    await asyncio.wait_for(done.wait(), timeout=15)
                except asyncio.TimeoutError:
                    # Страница не перекинула сама — ищем на ней кнопку с t.me / opentelegram и жмём
                    for fr in hop.frames:
                        try:
                            for t_href in await fr.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                                is_tg = classify(t_href, url) == "telegram" or "opentelegram" in t_href
                                if is_tg and not OTHER_MESSENGER.search(t_href):
                                    await hop.goto(t_href, wait_until="domcontentloaded", timeout=20_000)
                                    break
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(done.wait(), timeout=10)
                    except asyncio.TimeoutError:
                        pass
            if not done.is_set():
                # Ссылок нет — жмём всё, что похоже на «в Telegram / в бота» (кнопки без адреса, виджеты Salebot…)
                result["bot_hunt"] = await click_hunt(ctx, done)
            if not done.is_set() and (b := await bot_in_html(ctx)):
                chain.append(b)
                done.set()

        if not chain:
            # Скрипт «спасибо-страниц» (школа-F: thanks_pages[1] = '…/thanks1212', переход по времени эфира с name/email/phone
            # в адресе — там кнопка бота с личной меткой). У агента переход не случился, Tilda показала «Спасибо» на месте — идём сами
            try:
                html = await page.content()
            except Exception:
                html = ""
            thanks = re.findall(r"(?:thanks_pages\[\d\]|my_url\d?)\s*=\s*['\"](https?://[^'\"]+)['\"]", html)
            if thanks:
                from urllib.parse import quote
                p = persona.data
                q = "&".join(f"{k}={quote(str(v))}" for k, v in (("name", p.get("name")), ("email", p.get("email")),
                                                                   ("phone", re.sub(r"\D", "", str(p.get("phone") or "")))) if v)
                t_url = thanks[0] + ("&" if "?" in thanks[0] else "?") + q
                result["thanks_page"] = t_url
                hop = await ctx.new_page()
                try:
                    await hop.goto(t_url, wait_until="domcontentloaded", timeout=40_000)
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(done.wait(), timeout=15)
                except asyncio.TimeoutError:
                    for fr in hop.frames:
                        try:
                            for t_href in await fr.eval_on_selector_all("a[href]", "els => els.map(e => e.href)"):
                                if (classify(t_href, url) == "telegram" or "opentelegram" in t_href or BOT_HOP.search(t_href)) \
                                        and not OTHER_MESSENGER.search(t_href):
                                    await hop.goto(t_href, wait_until="domcontentloaded", timeout=20_000)
                                    break
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(done.wait(), timeout=10)
                    except asyncio.TimeoutError:
                        pass
                if not done.is_set():
                    result["bot_hunt"] = (result.get("bot_hunt") or []) + await click_hunt(ctx, done)
                if not done.is_set() and (b := await bot_in_html(ctx)):
                    chain.append(b)
                    done.set()
        if not chain:
            # Перехода нет — но форма могла отправиться и показать «Спасибо» прямо на месте
            for pg in ctx.pages:
                for fr in pg.frames:
                    try:
                        body = await fr.evaluate("document.body ? document.body.innerText : ''")
                    except Exception:
                        continue
                    if m := THANKS_RX.search(body):
                        result["thanks_text"] = body[max(0, m.start() - 40):m.end() + 80].strip().replace("\n", " ")
                        break
                if result.get("thanks_text"):
                    break
        if not chain and not result.get("thanks_text"):
            texts = []
            for fr in page.frames:
                try:
                    err = fr.locator(".t-form__errorbox-text, .t-input-error, .js-errorbox-all, .error-message, "
                                     ".alert-danger, .has-error .help-block")
                    texts += [t.strip() for t in await err.all_inner_texts() if t.strip()]
                except Exception:
                    pass
            result["error"] = "; ".join(dict.fromkeys(texts)) or "После отправки переход не произошёл"
        # Сессия браузера после заявки (агент залогинен в GetCourse школы): по ней дальше открываем ссылки
        # воронки — привязку Telegram к аккаунту, личные материалы, комнату эфира
        try:
            await ctx.storage_state(path=str(inv.path / "browser_state.json"))
        except Exception:
            pass
        await browser.close()

    result["chain"] = chain
    result["ok"] = bool(chain) or bool(result.get("thanks_text"))
    bots = [u for u in chain if classify(u, url) == "telegram"]
    if bots:
        result["telegram"] = parse_telegram(bots[-1])
    inv.write_json(f"{name}/submit.json", result)
    summary = (f"Агент отправил форму, ответ: переход в {chain[-1]}" if chain
               else f"Агент отправил форму, ответ на месте: «{result['thanks_text'][:120]}» (без перехода)"
               if result.get("thanks_text") else f"Форма не отправилась: {result['error']}")
    inv.log_event(name.split("/")[0], "submit", summary, files=[f"{name}/filled.png", f"{name}/after.png"])
    return result


TG_ANY = re.compile(r"(?:^|//)(?:t|telegram)\.me/|^tg://", re.I)
# Кнопки, ведущие в бота: «Продолжить в Telegram», «Получить в боте», «Перейти в чат-бот», значок Telegram
BOT_CLICK = re.compile(r"telegram|телеграм|в\s+бот|чат-?бот|бота\b|в\s+tg\b|тг-?бот", re.I)
NOT_BOT_CLICK = re.compile(r"share|поделит|канал|chann|отзыв|whatsapp|viber|vk\.|вконтакт|\bmax\b", re.I)


async def click_hunt(ctx, done: asyncio.Event, limit: int = 8) -> list[str]:
    """Нажать на странице(ах) кнопки, похожие на вход в бота, пока не случится переход в t.me/tg://.
    Возвращает тексты нажатых кнопок (для отчёта)."""
    clicked = []
    for pg in list(ctx.pages):
        for fr in list(pg.frames):
            try:
                cands = fr.locator("a:visible, button:visible, [role=button]:visible, .gc-msg-btn:visible").filter(
                    has_text=BOT_CLICK)
                n = await cands.count()
            except Exception:
                continue
            for i in range(min(n, limit)):
                if done.is_set() or len(clicked) >= limit:
                    return clicked
                b = cands.nth(i)
                try:
                    text = (await b.inner_text()).strip()[:60]
                    href = (await b.get_attribute("href")) or ""
                    if NOT_BOT_CLICK.search(text + " " + href) or OTHER_MESSENGER.search(text + " " + href):
                        continue
                    await b.click(timeout=4000)
                    clicked.append(text)
                    try:
                        await asyncio.wait_for(done.wait(), timeout=10)
                    except asyncio.TimeoutError:
                        pass
                except Exception:
                    continue
    return clicked


async def bot_in_html(ctx) -> str:
    """Переход в tg:// браузер не показывает — достаём адрес бота из кода открытых страниц."""
    for pg in ctx.pages:
        try:
            html = await pg.content()
        except Exception:
            continue
        m = (re.search(r"tg://resolve\?domain=(\w+bot)(?:&(?:amp;)?start=([\w-]+))?", html, re.I)
             or re.search(r"(?:t|telegram)\.me/(\w+bot)(?:\?start=([\w-]+))?", html, re.I))
        if m:
            return f"https://t.me/{m.group(1)}" + (f"?start={m.group(2)}" if m.group(2) else "")
    return ""


async def hunt_bot(url: str, inv: Investigation) -> dict | None:
    """Формы нет, прямой ссылки нет — открываем лендинг (с сессией после заявки) и жмём кнопки «в бота»."""
    found: list[str] = []
    done = asyncio.Event()

    def note(u: str):
        if TG_ANY.search(u) and parse_telegram(u.replace("tg://resolve?domain=", "https://t.me/").replace("&start=", "?start=")).get("is_bot"):
            found.append(u)
            done.set()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        state = inv.path / "browser_state.json"
        ctx = await browser.new_context(**DESKTOP, locale="ru-RU", storage_state=str(state) if state.exists() else None)
        ctx.on("request", lambda r: r.is_navigation_request() and note(r.url))
        page = await ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        await _dismiss_overlays(page)
        clicked = await click_hunt(ctx, done)
        if not found and (b := await bot_in_html(ctx)):
            found.append(b)
        await browser.close()
    if not found:
        return None
    u = found[0].replace("tg://resolve?domain=", "https://t.me/").replace("&start=", "?start=")
    inv.log_event("telegram", "bot_found", f"Бот найден кнопкой на лендинге ({', '.join(clicked) or 'код страницы'})", url=u)
    return parse_telegram(u)


def first_bot(landing: dict) -> dict | None:
    """Бот, указанный на лендинге напрямую (если формы нет)."""
    for c in landing.get("chains", []):
        if c.get("telegram"):
            return c["telegram"]
    for l in landing.get("links", []):
        if l.get("telegram", {}).get("is_bot"):
            return l["telegram"]
    return None


async def submit_form(url: str, inv: Investigation, persona: Persona, name: str = "form") -> dict:
    """name — папка в разведке: "form" для заявки с лендинга, "webinar/checkin" для входа на эфир.

    Если на странице несколько тарифов, агент выбирает бесплатный (по цене рядом с формой). Если форма всё же
    увела на оплату (платный тариф — создан заказ), пробуем следующую форму: нам нужна бесплатная ветка воронки.
    """
    from .magnets import is_payment
    from .persona import fresh
    res = await _submit_once(url, inv, persona, name, 0)
    if res.get("gc_forbidden") and not res.get("ok"):
        # GetCourse ответил «Forbidden»: школа заблокировала основную почту агента (школа-F — аккаунт школы-F,
        # школа-A). Повторяем с почтой-меткой: письма придут в тот же ящик, а для школы это новый человек.
        # Метка сохраняется в persona.json разведки — чекины на эфиры пойдут с ней же
        old = persona.data["email"]
        persona.data["email"] = fresh(old)
        persona.save()
        inv.log_event(name.split("/")[0], "email_blocked",
                      f"Школа отклонила заявку («Forbidden») — похоже, заблокировала почту {old}. Повторяю с {persona.data['email']} "
                      "(письма придут в тот же ящик)")
        res = await _submit_once(url, inv, persona, name, 0)
    tries = 1
    # Для входа на эфир другую форму не пробуем: если первая увела на оплату, вторая создаст ещё один заказ
    while ("checkin" not in name and any(is_payment(u) for u in res.get("chain", []))
           and tries < min(res.get("forms_total", 0), 3)):
        inv.log_event(name.split("/")[0], "paid_branch",
                      f"Форма вела на оплату (платный тариф{', ' + res['price_label'] if res.get('price_label') else ''}) "
                      f"— пробую другую форму на странице")
        res = await _submit_once(url, inv, persona, name, tries)
        tries += 1
    return res
