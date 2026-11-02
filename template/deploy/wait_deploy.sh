#!/bin/bash
# Выкладка нового кода, когда сервер свободен: нет живых эфиров, расшифровок, браузеров и эфиров в ближайшие 5 минут.
# Перезапуск службы обрывает запись эфира — поэтому ждём окна, а не перезапускаем сразу.
#
# Подготовка:  tar czf - --exclude=__pycache__ scout | ssh root@<сервер> 'cat > /root/pending/scout.tgz'
# Запуск:      systemd-run --unit=scout-pending-deploy /root/pending/wait_deploy.sh
# Лог:         /root/pending/deploy.log  (DONE — выложено)
#
# Живой считается только комната, чей state.json обновлялся последние 15 минут: зависшая комната с вечным
# статусом «live» иначе блокировала бы выкладку сутками.
APP=${SCOUT_HOME:-/opt/scout}
DATA=$APP/data
LOG=/root/pending/deploy.log
for i in $(seq 1440); do   # до 2 суток, проверка раз в 2 минуты
  read -r w t s <<<"$(python3 - "$DATA" <<'PY'
import datetime, glob, json, os, sys, time
data = sys.argv[1]
fresh = lambda p: time.time() - os.path.getmtime(p) < 900
live = sum(1 for p in glob.glob(f"{data}/investigations/*/webinar*/state.json")
           if fresh(p) and json.load(open(p)).get("status") in ("starting", "checkin", "waiting", "live", "downloading"))
trans = sum(1 for p in glob.glob(f"{data}/investigations/*/webinar*/transcript_state.json")
            if fresh(p) and json.load(open(p)).get("status") == "running")
now = datetime.datetime.now()
try:
    items = json.load(open(f"{data}/webinars.json"))
except Exception:
    items = []
soon = sum(1 for i in items if i.get("status") == "scheduled" and i.get("start_at")
           and 0 <= (datetime.datetime.fromisoformat(i["start_at"]) - now).total_seconds() < 300)
print(live, trans, soon)
PY
)"
  b=$(pgrep -u scout -f "chrom" -a | grep -v crashpad | grep -vc -- "--type=")
  if [ "$((w + t + s + b))" = "0" ]; then
    echo "$(date) свободно — выкладываю" >> $LOG
    systemctl stop scout
    [ -f /root/pending/migrate.py ] && python3 /root/pending/migrate.py >> $LOG 2>&1
    tar xzf /root/pending/scout.tgz -C $APP && chown -R scout:scout $APP/scout
    systemctl start scout; sleep 10
    echo "$(date) служба: $(systemctl is-active scout)" >> $LOG
    echo DONE >> $LOG
    exit 0
  fi
  [ $((i % 15)) = 1 ] && echo "$(date) занято: эфиры=$w расшифровки=$t скоро=$s браузеры=$b" >> $LOG
  sleep 120
done
echo "$(date) не дождался — проверь зависшие комнаты (ps chrome) и выложи вручную" >> $LOG
