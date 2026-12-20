#!/usr/bin/env bash
# Установка бота вакансий на VPS с Ubuntu/Debian. Запуск (от root):
#   curl -fsSL https://raw.githubusercontent.com/MaksDe94/offshore-jobs-bot/main/install.sh | bash
# Скрипт спросит токен бота (или возьмёт из переменной TELEGRAM_TOKEN). Повторный запуск обновляет бота и не трогает сохранённые данные.
set -euo pipefail

REPO="https://github.com/MaksDe94/offshore-jobs-bot"
BASE=/opt/jobbot
APP=$BASE/app
DATA=$BASE/data
ENV_FILE=/etc/jobbot.env

if [ "$(id -u)" -ne 0 ]; then
  echo "Запусти от root (или через sudo)."; exit 1
fi

echo "==> Устанавливаю пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=600 update -qq
apt-get -o DPkg::Lock::Timeout=600 install -y -qq git python3 python3-venv ca-certificates >/dev/null

id jobbot >/dev/null 2>&1 || useradd --system --home-dir "$BASE" --shell /usr/sbin/nologin jobbot
mkdir -p "$BASE" "$DATA"

echo "==> Скачиваю код"
if [ -d "$APP/.git" ]; then
  git -c safe.directory="$APP" -C "$APP" pull --ff-only -q
else
  git clone -q "$REPO" "$APP"
fi

echo "==> Ставлю зависимости Python"
python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install -q --upgrade pip
"$BASE/venv/bin/pip" install -q -r "$APP/requirements.txt"

# перенос истории отправленных вакансий из репозитория (чтобы не прислать их заново)
for f in seen.json chat.json; do
  if [ -f "$APP/$f" ] && [ ! -f "$DATA/$f" ]; then cp "$APP/$f" "$DATA/$f"; fi
done

if [ ! -f "$ENV_FILE" ]; then
  TOKEN="${TELEGRAM_TOKEN:-}"   # можно передать заранее (cloud-config при создании сервера)
  if [ -z "$TOKEN" ]; then
    echo
    read -rsp "Вставь токен бота от @BotFather и нажми Enter: " TOKEN < /dev/tty
    echo
  fi
  TOKEN="$(printf '%s' "$TOKEN" | tr -d '[:space:]')"
  if [ -z "$TOKEN" ]; then echo "Токен пустой, прерываю."; exit 1; fi
  umask 077
  cat > "$ENV_FILE" <<EOF
TELEGRAM_TOKEN=$TOKEN
DATA_DIR=$DATA
CHECK_MINUTES=5
LINKEDIN_MINUTES=30
EOF
fi
chmod 600 "$ENV_FILE"
chown -R jobbot:jobbot "$BASE"

cat > /etc/systemd/system/jobbot.service <<EOF
[Unit]
Description=Offshore jobs Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
User=jobbot
WorkingDirectory=$APP
EnvironmentFile=$ENV_FILE
ExecStart=$BASE/venv/bin/python $APP/server.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable -q jobbot
systemctl restart jobbot
sleep 3
if systemctl is-active -q jobbot; then
  echo
  echo "✅ Бот запущен. Проверь Telegram — должно прийти сообщение «Бот запущен на сервере»."
  echo "   Логи:        journalctl -u jobbot -f"
  echo "   Перезапуск:  systemctl restart jobbot"
else
  echo "❌ Бот не запустился. Последние строки лога:"
  journalctl -u jobbot -n 30 --no-pager
  exit 1
fi
