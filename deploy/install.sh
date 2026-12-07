#!/usr/bin/env bash
set -Eeuo pipefail

APP_ROOT="/opt/max-vk"
REPO_URL="https://github.com/Holy-ganka/1.git"
BRANCH="new-bot"

fail() {
  echo
  echo "ОШИБКА: $1" >&2
  exit 1
}

if [[ "$EUID" -ne 0 ]]; then
  fail "Запусти установщик от root: sudo bash deploy/install.sh"
fi

if [[ ! -f /etc/os-release ]]; then
  fail "Не удалось определить Linux-дистрибутив. Нужна Ubuntu LTS или Debian 12+."
fi
. /etc/os-release
case "$ID" in
  ubuntu|debian) ;;
  *) fail "Поддерживаются Ubuntu и Debian. Обнаружено: $ID" ;;
esac

if [[ -d "$APP_ROOT/app" ]]; then
  fail "Каталог $APP_ROOT/app уже существует. Установщик не будет перезаписывать его."
fi

echo "=== Автопостинг MAX → VK: установка VPS ==="
echo
echo "Перед запуском установщика у домена должна быть A-запись на публичный IPv4 этого VPS."
read -r -p "Домен или поддомен (например, bot.example.ru): " DOMAIN
DOMAIN="$(printf '%s' "$DOMAIN" | tr '[:upper:]' '[:lower:]')"
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || fail "В домене допустимы только латинские буквы, цифры, точки и дефисы."
[[ "$DOMAIN" == *.* ]] || fail "Укажи полноценный домен, например bot.example.ru."
[[ "$DOMAIN" != .* && "$DOMAIN" != *. && "$DOMAIN" != *..* ]] || fail "Проверь написание домена."

DNS_IP="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1 {print $1}' || true)"
[[ -n "$DNS_IP" ]] || fail "Домен $DOMAIN пока не разрешается в IPv4. Сначала создай A-запись и повтори установку."
PUBLIC_IPV4="$(curl -4fsS --max-time 10 https://api.ipify.org || true)"
if [[ -n "$PUBLIC_IPV4" && "$DNS_IP" != "$PUBLIC_IPV4" ]]; then
  fail "A-запись $DOMAIN указывает на $DNS_IP, а публичный IPv4 этого VPS — $PUBLIC_IPV4. Укажи прямую DNS-only A-запись на адрес VPS."
fi
echo "DNS A-запись найдена: $DOMAIN → $DNS_IP"
echo

read -r -s -p "Вставь токен MAX-бота @se15168925_bot: " MAX_BOT_TOKEN
echo
[[ -n "$MAX_BOT_TOKEN" ]] || fail "Токен MAX не может быть пустым."
[[ "$MAX_BOT_TOKEN" != *$'\n'* ]] || fail "Токен содержит перенос строки."

echo
echo "Устанавливаю необходимые системные пакеты..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y ca-certificates curl git openssl python3

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Устанавливаю Docker Engine и Docker Compose..."
  curl -fsSL https://get.docker.com -o /tmp/get-docker.sh
  sh /tmp/get-docker.sh
  rm -f /tmp/get-docker.sh
fi

docker --version
docker compose version

echo
echo "Загружаю проект, ветка $BRANCH..."
mkdir -p "$APP_ROOT"
git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$APP_ROOT/app"
mkdir -p "$APP_ROOT/app/deploy"

POSTGRES_PASSWORD="$(openssl rand -hex 32)"
MAX_WEBHOOK_SECRET="$(openssl rand -hex 32)"
FERNET_KEY="$(python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"

umask 077
cat > "$APP_ROOT/app/deploy/.env" <<EOF
DOMAIN=$DOMAIN
POSTGRES_DB=maxvk
POSTGRES_USER=maxvk
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
MAX_BOT_TOKEN=$MAX_BOT_TOKEN
MAX_WEBHOOK_SECRET=$MAX_WEBHOOK_SECRET
FERNET_KEY=$FERNET_KEY
INITIAL_MAX_CHANNEL_IDS=-76223426802995
EOF
chmod 600 "$APP_ROOT/app/deploy/.env"
unset MAX_BOT_TOKEN POSTGRES_PASSWORD MAX_WEBHOOK_SECRET FERNET_KEY

if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow OpenSSH >/dev/null || true
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
fi

echo
echo "Запускаю PostgreSQL, бота и HTTPS-прокси..."
cd "$APP_ROOT/app/deploy"
docker compose --env-file .env -f compose.yaml up -d --build

echo
echo "Проверяю HTTPS и работу сервиса..."
HEALTH_OK=0
for attempt in $(seq 1 36); do
  if curl --fail --silent --show-error --max-time 8 "https://$DOMAIN/health" >/tmp/max-vk-health.json 2>/dev/null; then
    HEALTH_OK=1
    break
  fi
  sleep 5
done

if [[ "$HEALTH_OK" -eq 1 ]]; then
  cat /tmp/max-vk-health.json
  rm -f /tmp/max-vk-health.json
  echo
  echo "ГОТОВО: сервис запущен."
  echo "Адрес проверки: https://$DOMAIN/health"
  echo "Webhook MAX: https://$DOMAIN/max/webhook"
  echo
  echo "В MAX открой бота @se15168925_bot и нажми Start."
else
  echo
  echo "Сервис запущен, но HTTPS-проверка пока не прошла."
  echo "Проверь, что в панели VPS разрешены входящие TCP-порты 80 и 443,"
  echo "а DNS A-запись $DOMAIN указывает на публичный IPv4 этого VPS."
  docker compose --env-file .env -f compose.yaml logs --tail=60 app caddy || true
  exit 1
fi
