#!/usr/bin/env bash
# Первичная настройка сервера разведчика (Ubuntu 24.04). Запускать от root, повторный запуск безопасен.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

echo "== Часовой пояс: Москва (время в разведках как у команды)"
timedatectl set-timezone Europe/Moscow

echo "== Подкачка 4 ГБ (страховка: эфир в Chrome + расшифровка одновременно)"
if [ ! -f /swapfile ]; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== Пакеты"
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip git curl unzip rsync ffmpeg nginx certbot python3-certbot-nginx \
  fonts-noto fonts-noto-color-emoji fonts-dejavu ufw \
  xvfb pulseaudio pulseaudio-utils >/dev/null   # Xvfb + звук: креативы и запись Zoom

echo "== Google Chrome (у встроенного Chromium нет кодеков H.264 — без него не играют эфиры)"
if ! command -v google-chrome >/dev/null; then
  curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
  apt-get install -y -qq /tmp/chrome.deb >/dev/null && rm /tmp/chrome.deb
fi

echo "== Пользователь scout (агент работает не от root)"
id scout >/dev/null 2>&1 || useradd -m -s /bin/bash scout
mkdir -p /opt/scout && chown scout:scout /opt/scout

echo "== Файрвол: только SSH и веб"
ufw allow OpenSSH >/dev/null && ufw allow 'Nginx Full' >/dev/null && ufw --force enable >/dev/null

echo "== Готово"
google-chrome --version; python3 --version; ffmpeg -version | head -1; free -h | grep -i swap
