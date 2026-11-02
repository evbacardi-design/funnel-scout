# Операции

Команды — на сервере, от root; Python агента — от пользователя `scout`:
`cd /opt/scout && sudo -u scout HOME=/home/scout .venv/bin/python …`

## Сервер занят? (проверять перед любым перезапуском)

- живые комнаты: `webinar*/state.json` со статусом starting/checkin/waiting/live/downloading **и свежим mtime**
  (меньше 15 мин; старый — зависшая комната, см. troubleshooting);
- расшифровки: `transcript_state.json` = running;
- расписание: `webinars.json` — эфиры в ближайшие минуты;
- браузеры: `pgrep -u scout -f chrom -a | grep -v -- --type=`.

## Выкладка

1. Локально проверить синтаксис/логику (тест-клиент Flask, маленький скрипт). Без проверки не выкладывать.
2. Сервер свободен → `tar czf - --exclude=__pycache__ scout | ssh root@SERVER 'tar xzf - -C /opt/scout && chown -R scout:scout /opt/scout/scout && systemctl restart scout'`.
3. Занят (обычно) → положить пакет и ждать окна:
   ```
   tar czf - --exclude=__pycache__ scout | ssh root@SERVER 'cat > /root/pending/scout.tgz'
   ssh root@SERVER 'systemctl reset-failed scout-pending-deploy; systemd-run --unit=scout-pending-deploy /root/pending/wait_deploy.sh'
   ```
   Результат — `/root/pending/deploy.log` (`DONE`). Юнит одноразовый. Сказать пользователю: «заработает после выкладки».
4. После сбоя/зависания перед стартом: `tools/reset_rooms.py` (просмотр) → `--apply` при остановленной службе.

## Важный эфир — гарантированно

- **Вся воронка важная**: добавить папку разведки в `data/priority.json` (`["2026-…_school.example"]`) — её эфиры
  идут вне очереди из `MAX_PARALLEL` комнат, в панели у неё ⭐. Ссылку агент берёт сам из бота/канала/письма.
- **Конкретный эфир по известной ссылке** — `tools/room.py` таймером systemd (команда в шапке файла), в срезе
  `scout.slice`. Совпадающие строки службы в `webinars.json` перевести в `cancelled` (уже спящая задача службы
  меняет поведение только по `cancelled`; правка `start_at` на неё не действует).
- **Пропущенный день автовебинара**: автовебинары обычно крутятся каждый день в то же время по той же ссылке —
  зайти `tools/room.py` по ссылке этого дня в то же время. Если на странице «вебинар завершился» и в слот ничего
  не показывают — школа повторов не даёт, сказать прямо.
- Не ставить больше 4–5 комнат на одно время на 6 ГБ — разнести на разные дни.

## Добавить участника

`python -m scout add-user <логин> "<Имя>"` — печатает пароль, перезапуск не нужен. Передать пароль лично.

## Остановить / убрать разведку

Папку → `data/archive/`, её строки — из `webinars.json`, её каналы — из `data/telegram/channels.json`. Живую запись
остановить: SIGTERM ffmpeg/yt-dlp (mp4 дописывает индекс; kill -9 оставит битый файл), закрыть её Chrome. Задачи в
памяти службы могут пересоздать пустую папку до перезапуска — удалить её позже.

## Чистка комнат

Пустые комнаты (повторы, заставки, оборванные, ошибки входа — без видео ни на сервере, ни на Диске) переносить в
`data/archive/rooms/<разведка>/<webinar_N>`, не трогая живые (свежий `state.json`).

## Видео ушло на Диск без расшифровки

```
rclone copy gdrive:Scout/<разведка>/<webinar_N>/video.mp4 /opt/scout/data/investigations/<разведка>/<webinar_N>/
```
и в `state.json`: `night_transcribe: true`, `video_on_drive: false` → расшифруется ночью.

## Прогрев в канале автора

`tools/api.py POST /api/investigations/<папка>/warmup '{"url": "https://t.me/<канал>/<пост>"}'` — посты начиная с
этого (до 500) и дальше новые.

## Сервер не отвечает

Ping есть, SSH и панель молчат → кончилась память. Подождать 5–10 мин; нет — принудительная перезагрузка в панели
хостинга (делает пользователь). После: остановить `scout`, `reset_rooms.py --apply`, проверить видео (`ffprobe`),
запустить, **заново поставить таймеры `scout-*`** (systemd-run не переживают ребут).
