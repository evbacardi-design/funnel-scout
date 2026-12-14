# Устройство

## Один процесс

`python -m scout ui` (служба `scout`) — Flask-панель на 127.0.0.1:8765 (наружу через nginx) и в том же процессе
поток агента со своим asyncio-циклом. Панель кладёт задачи в цикл: `agent.submit(coro)`.

```
Flask-панель ──submit()──► цикл агента
                            ├─ TelegramAgent    Telethon: боты, каналы, лид-магниты
                            ├─ MailAgent.run    IMAP раз в минуту
                            ├─ storage.sync_loop    Google Диск раз в час
                            ├─ miro.refresh_loop    схемы раз в час
                            ├─ webinar.night_loop   расшифровки 01:00–07:00
                            ├─ autowebinar          эфиры по расписанию (≤ MAX_PARALLEL комнат)
                            ├─ offers.daily_loop    05:00: новые ссылки оплаты → цены, рассрочка, банки
                            ├─ creatives.loop       реклама на площадках (почти без перерыва, SCOUT_CREATIVES)
                            ├─ seo.weekly_loop      понедельник 06:00: подсказки Яндекса/Google → ИИ-разбор
                            └─ insights.weekly_loop понедельник 08:00: «Анализ» воронок через ИИ (нужен ключ)
Отдельные процессы: Chrome (Playwright) на каждую комнату/форму; yt-dlp/ffmpeg на каждую запись.
```

Всё, что агент делает, пишется в хронологию разведки `events.jsonl` через
`Investigation.log_event(channel, kind, summary, files=, url=)`. Блокирующее (whisper, rclone, ffprobe) —
через `asyncio.to_thread`.

## Путь разведки (`agent.Agent.investigate`)

1. `Investigation.create` → `data/investigations/<ГГГГ-ММ-ДД_ЧЧММСС>_<домен>/meta.json`.
2. `landing.scout_landing` — сохранить страницу, найти формы, кнопки, ссылки; пройти редиректы.
3. Форма или кнопка-призыв → `form.submit_form`: заполнить, отправить, пройти цепочку до бота.
4. Бота нет → `form.hunt_bot` (жмёт «в Telegram»), `first_bot` (прямая ссылка на лендинге).
5. Нашёлся бот → `TelegramAgent.start_bot`: дальше агент ведёт переписку сам (кнопки, ответы, подписки, ссылки).
6. Ссылки на эфир из бота/канала/письма → `autowebinar.schedule` → в нужное время `webinar.attend`.
7. Письма школы → `MailAgent._match` (по домену) → лид-магниты, бот, эфиры.

Ссылка `t.me/…` в панели = отдельная разведка бота или канала.

## Модули `scout/`

| Модуль | Что делает |
|---|---|
| `config.py` | Пути и настройки из `.env` |
| `agent.py` | Оркестратор, фоновые циклы |
| `investigation.py` | Папка разведки, хронология, повторы (`find_previous`), владельцы и папки-ссылки |
| `persona.py` | Персона агента; случайные ответы на развилки → `persona.json` |
| `landing.py` | Сохранение лендинга, поиск форм/кнопок/ссылок, редиректы |
| `form.py` | Заполнение и отправка форм (Tilda, виджеты GetCourse, попапы, маски телефона), путь до бота |
| `telegram_agent.py` | Боты, каналы (сбор и слежка), лид-магниты, привязка аккаунта GetCourse к Telegram |
| `magnets.py` | Сбор лид-магнитов браузером; `is_payment` — ссылки оплаты не открываются |
| `email_agent.py` | IMAP, раскладка писем по разведкам, подтверждение почты |
| `accounts.py` | Логины/пароли кабинетов школ из писем «Добро пожаловать» |
| `autowebinar.py` | Распознать ссылку на эфир и время, прийти к началу, повторы, очередь, важные разведки |
| `webinar.py` | Комната: вход, Chrome, перехват видео, запись, заставки, сторож зависаний, ночные расшифровки |
| `chat.py`, `analysis.py` | Чат эфира; где начинается продажа, цены с таймкодами |
| `transcribe.py` | faster-whisper на CPU, куски по 10 мин |
| `storage.py` | Google Диск через rclone |
| `miro.py` | Схема пути клиента на доске Miro |
| `offers.py` | Страницы оплаты (только смотрит, `SCOUT_OFFERS`): цены, рассрочка, сроки; банки школы → `banks.json`, вкладка «🏦 Банки», срез дня в `banks_history.jsonl` |
| `zoom.py` | Эфиры в Zoom: веб-клиент в Chrome на Xvfb + свой звуковой выход PulseAudio, запись экрана ffmpeg (x11grab + pulse) |
| `creatives.py` | Реклама рынка: Chrome с постоянным профилем на Xvfb, прогрев сайтами школ, поиск, статьи; блоки «Реклама» → вкладка «🎯 Креативы» с категориями. На рекламу не нажимает |
| `seo.py`, `seo_mine.py` | SEO: подсказки Яндекса/Google по темам (без ключей), Google Trends; вопросы зрителей из чатов эфиров, карта тем, что заходит в каналах конкурентов |
| `llm.py` | Общий вход к ИИ: ключ `sk-ant-…` → Anthropic, `sk-or-v1-…` → OpenRouter |
| `insights.py`, `seo_ai.py` | «📊 Анализ» воронок (цепочка вокруг эфира, выводы ИИ) и «🤖 ИИ-разбор» SEO — Markdown-отчёты |
| `web/app.py`, `web/auth.py`, `web/index.html` | Панель, вход по логинам, API |

Правило проекта: каждый новый модуль показывает свои данные в панели.

## Данные `data/`

| Что | Где |
|---|---|
| Разведки | `investigations/<папка>/` |
| Убранное (не удаляем) | `archive/` |
| Расписание эфиров | `webinars.json`: `inv, url, key, status, start_at, rel, slots, repeat` |
| Важные разведки (эфиры вне очереди) | `priority.json`: список папок |
| Telegram | `telegram/agent.session` (беречь!), `tracked.json`, `channels.json` |
| Панель | `users.json` (хэши паролей), `secret.key` |
| Кабинеты школ | `accounts.json` |
| Miro | `miro.json` |
| Ключ ИИ | `anthropic.key` (или `.env`) |
| Банки по дням | `banks_history.jsonl` |
| Креативы | `creatives/` (профиль браузера, `items.json`, картинки) |
| SEO, анализ | `seo/<логин>/`, `insights/<логин>/` |
| Лог | `scout.log` |

Статусы эфира в расписании: `scheduled → recording → done | duplicate | timeout | error | missed | later`,
`cancelled` (снят вручную), `external` (идёт отдельным процессом `tools/room.py`).

### Папка разведки

```
meta.json        source_url, created_at, created_by, owner; у папки-ссылки — copy_of
events.jsonl     хронология касаний
persona.json     персона + ответы на развилках
landing/         скриншоты, page.html/mhtml, links.json, summary.md
form/            filled.png, after.png, submit.json (цепочка, бот)
telegram/        state.json, messages.jsonl, media/
email/NN_тема/   body.html/txt, full.png
magnets/NN_…/    лид-магниты; каналы — posts.jsonl, posts.txt
offers.json      ссылки на оплату; offers/NN_…/ — открытые страницы оплаты (page.html, скриншот, цены)
banks.json       банки и рассрочки школы (кэш, пересчитывается)
browser_state.json  сессия браузера после заявки (личные метки выдаются залогиненному)
webinar[_N]/     state.json, shots/, video.mp4, chat.*, transcript.*, analysis.json
```
`webinar*/state.json`: `status`, `video`, `sources`, `partial` (с пропусками), `duplicate_of`,
`night_transcribe` (ждёт ночной расшифровки), `video_on_drive`.

## API панели

Все маршруты, кроме `/login`, `/logout`, `/privacy`, — после входа. Маршруты разведки проходят через
`_inv_dir(name)`: чужая разведка → 404, папка-ссылка → отдаёт оригинал.

| Метод и путь | Что |
|---|---|
| `GET /api/investigations` | Свои разведки + задачи + «что пишется сейчас» |
| `GET /api/investigations/<папка>` | Всё по разведке |
| `POST /api/run {url, force}` | Новая разведка (своя такая есть → 409 duplicate; есть у другого → copied) |
| `POST …/start-bot` | Запустить бота по `form/submit.json` |
| `POST …/webinar {url}` | Зайти на эфир сейчас |
| `POST …/autowebinar {url, slots, repeat}` | Автовебинар на ежедневные слоты |
| `POST …/collect {url}` | Собрать ссылку заново |
| `POST …/warmup {url: t.me/канал/N}` | Прогрев: посты канала автора начиная с поста N |
| `POST …/transcribe?w=webinar_2` | Расшифровать сейчас |
| `GET …/transcript`, `…/chat`; `POST …/miro` | Расшифровка, чат, схема |
| `/files/…`, `/video/…`, `/download/…`, `/download-zip/<папка>` | Файлы, видео (с Диска, Range), архив |

Со скрипта на сервере — `tools/api.py` (подписывает cookie ключом панели).

## Пространства участников

`meta.json.owner` — логин участника; без owner — `SCOUT_DEFAULT_OWNER`. Участник видит свои разведки и чужие,
добавленные ему папкой-ссылкой (`copy_of`, когда он запускал уже пройденную воронку). Письма и проверка повторов
папки-ссылки пропускают. Miro — общая доска. Telegram, почта, телефон агента — общие для всех.

Командные логины: `add-user team1 "Имя" --space team` — человек входит своим паролем, а видит пространство `team`
(разведки, очередь, анализ, SEO общие), в «кто запустил» пишется его имя. Главный участник (`SCOUT_DEFAULT_OWNER`)
важнее остальных в очереди комнат (`autowebinar._room_slot`, `GUEST_MAX`) и в ночных расшифровках; во вкладке
«Банки» видит разведки всех.
