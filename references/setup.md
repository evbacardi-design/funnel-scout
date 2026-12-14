# Установка с нуля

Порядок: аккаунты агента → локальная проверка → сервер → вход в Telegram → панель → первая разведка.
Секреты пользователь вписывает сам в `.env`; ты подсказываешь, где их взять.

## 1. Аккаунты агента (делает пользователь)

1. **Почта.** Новый Gmail только для агента. Включить двухэтапную проверку → «Пароли приложений» → создать пароль
   (16 букв) → это `IMAP_PASSWORD`, адрес → `IMAP_USER` и `SCOUT_EMAIL`. Агент читает Входящие и Спам, только чтение.
2. **Телефон и Telegram.** Отдельная SIM/номер → Telegram-аккаунт агента (имя — как у персоны). Номер →
   `SCOUT_PHONE`.
3. **Ключи Telegram.** С аккаунта агента: https://my.telegram.org → API development tools → создать приложение →
   `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`.
4. **Персона.** Имя и фамилия, которыми агент подписывается в формах → `SCOUT_NAME`. Ответы на вопросы-развилки
   («кто вы», «ваш доход», «ниша») агент выбирает случайно и пишет в `persona.json` разведки — так видно, по какой
   ветке шла воронка. Незнакомые обязательные поля («Компания», «Город»…) — правдоподобные ответы из
   `form.EXTRA_ANSWERS` (можно поправить под себя).

## 2. Локальная проверка (Windows/macOS/Linux)

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt        # Windows: .venv\Scripts\pip
.venv/bin/playwright install chromium
cp .env.example .env                             # заполнить
.venv/bin/python -m scout landing https://<лендинг>   # сохранит страницу в data/investigations/…, заявку НЕ шлёт
```
Панель локально (`python -m scout ui` → http://127.0.0.1:8765) можно смотреть, но **агента с Telegram локально
держать нельзя, если он уже работает на сервере** — сессия одна.

## 3. Сервер

Требования: Ubuntu 24.04, 4 vCPU, 6–8 ГБ ОЗУ, 100+ ГБ SSD (видео эфира 1–3 ГБ, после расшифровки уезжает на Диск).
Если Telegram в стране сервера блокируется — сервер в другой стране. Видео-CDN школ иногда надёжнее с IP той же
страны, что и школы — это компромисс, отметь его пользователю.

```
scp deploy/setup_server.sh root@SERVER: && ssh root@SERVER bash setup_server.sh
```
Скрипт: часовой пояс (по умолчанию Москва — время эфиров в сообщениях школ разбирается во времени сервера;
для другой страны поменяй и `timedatectl`, и ожидания в `autowebinar.parse_start`), swap 4 ГБ, Chrome (у встроенного
Chromium нет кодеков H.264 — без него не играют эфиры), ffmpeg, nginx, certbot, пользователь `scout`, файрвол.

Код и окружение:
```
tar czf - --exclude=__pycache__ --exclude=.venv --exclude=data scout tools deploy requirements.txt \
  | ssh root@SERVER 'tar xzf - -C /opt/scout && chown -R scout:scout /opt/scout'
ssh root@SERVER
  sudo -u scout python3 -m venv /opt/scout/.venv
  sudo -u scout /opt/scout/.venv/bin/pip install -r /opt/scout/requirements.txt
  sudo -u scout HOME=/home/scout /opt/scout/.venv/bin/playwright install chromium
  # .env → /opt/scout/.env (владелец scout, права 600)
  cp /opt/scout/deploy/scout.slice /opt/scout/deploy/scout.service /etc/systemd/system/
  systemctl daemon-reload && systemctl enable scout
  mkdir -p /root/pending && cp /opt/scout/deploy/wait_deploy.sh /root/pending/ && chmod +x /root/pending/wait_deploy.sh
```
nginx: `deploy/nginx-scout.conf` → `/etc/nginx/sites-available/scout` (вписать домен), включить, `certbot --nginx -d ДОМЕН`.
Потолок памяти в `scout.slice` рассчитан на 6 ГБ — для 8 ГБ поднять (комментарий в файле).

## 4. Первый вход в Telegram

Служба должна быть остановлена:
```
systemctl stop scout
cd /opt/scout && sudo -u scout HOME=/home/scout .venv/bin/python -m scout tg-login   # код придёт на телефон агента
systemctl start scout
```
Сессия — `data/telegram/agent.session`. Беречь, не копировать на другую машину, не коммитить.

## 5. Панель и участники

```
cd /opt/scout && sudo -u scout HOME=/home/scout .venv/bin/python -m scout add-user admin "Имя"   # печатает пароль
```
`SCOUT_DEFAULT_OWNER` в `.env` = логин главного участника. У каждого участника свои разведки; если участник
запускает воронку, которую уже прошёл другой, агент не идёт второй раз — участник получает готовую разведку.

## 6. Необязательное

- **Miro**: `MIRO_TOKEN` → кнопка «Нарисовать схему» в разведке; одна общая доска «Воронки конкурентов».
- **Google Диск**: `rclone config` от пользователя `scout` (remote `gdrive`, scope `drive.file`), папка `Scout`.
  Библиотека синхронизируется раз в час, видео после расшифровки уходит на Диск и через сутки удаляется с сервера.
  Плеер панели: `deploy/scout-drive.service` (rclone serve http на 127.0.0.1:8790).
  Лучше свой OAuth client_id Google в rclone — общий rclone-ключ может перестать работать.

- **ИИ-анализ**: ключ Anthropic или OpenRouter — на странице «📊 Анализ» панели (или `.env`).
- **Страницы оплаты** (`SCOUT_OFFERS`, по умолчанию 1): агент открывает ссылки оплаты и сохраняет цены, рассрочку,
  банки; ничего не вводит и не платит, но на GetCourse переход создаёт неоплаченный заказ на агента. Спроси
  пользователя, согласен ли он; нет — `SCOUT_OFFERS=0`.
- **Креативы и Zoom** нужны Xvfb, PulseAudio и Google Chrome (ставит `setup_server.sh`). Креативы выключаются
  `SCOUT_CREATIVES=0` — на 6 ГБ памяти это разумно, если пишется много эфиров одновременно.

## 7. Первая разведка — проверка вместе с пользователем

Вставить ссылку лендинга в панель → через 1–3 минуты в разведке: лендинг (скриншоты), заявка (`form/filled.png`,
`form/after.png`), бот (сообщения). Если чего-то нет — [troubleshooting.md](troubleshooting.md).
