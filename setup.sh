#!/usr/bin/env bash
# Установка БитВинчика на сервер Ubuntu одной командой: sudo bash setup.sh
set -e
cd "$(dirname "$0")"

if [ "$(id -u)" -ne 0 ]; then
  echo "Запусти так: sudo bash setup.sh"
  exit 1
fi

# Файл подкачки, чтобы не упасть на маленьком сервере (1 ГБ памяти)
if [ -z "$(swapon --show)" ]; then
  echo ">> Создаю swap 2 ГБ"
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Docker
if ! command -v docker >/dev/null 2>&1; then
  echo ">> Устанавливаю Docker"
  curl -fsSL https://get.docker.com | sh
fi

# Настройки (спрашиваем только в первый раз)
if [ ! -f .env ]; then
  read -r -p "Вставь токен бота от @BotFather: " TOKEN
  read -r -p "Твой Telegram ID от @userinfobot (можно оставить пустым): " ADMIN
  TOKEN=$(echo "$TOKEN" | tr -d '[:space:]')
  ADMIN=$(echo "$ADMIN" | tr -d '[:space:]')
  PASS=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
  cat > .env <<EOT
BOT_TOKEN=$TOKEN
ADMIN_IDS=$ADMIN
DB_PASSWORD=$PASS
EOT
  chmod 600 .env
fi

echo ">> Запускаю бота (первая сборка займёт пару минут)"
docker compose up -d --build

echo
echo "Готово! Бот работает и сам поднимется после перезагрузки сервера."
echo "Посмотреть логи:  sudo docker compose logs -f bot"
echo "Обновить бота:    git pull && sudo bash setup.sh"
