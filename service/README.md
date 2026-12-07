# MAX → VK Autoposter

Multi-user service: each MAX user can connect MAX channels and VK communities, create independent MAX → VK links, pause links and view publication history.

## Features in this first version

- MAX chat bot menu (no separate mini-app required).
- Multiple MAX channels and multiple VK communities per user.
- Secure, one-time HTTPS form for adding each VK community access key.
- Community keys are encrypted with Fernet before being stored in PostgreSQL; keys are never sent in MAX chat messages.
- MAX Webhook receiver with shared-secret validation and an event queue.
- Per-link duplicate protection.
- Text posts are copied to VK with a link to the original MAX post. Photos and videos are not uploaded in this first release because VK does not allow community keys to call its media upload endpoint.
- Link pause/resume and publication history.

## Runtime configuration

Required environment variables:

- `DATABASE_URL` — PostgreSQL connection string. The VPS Compose bundle runs PostgreSQL in a private Docker network.
- `MAX_BOT_TOKEN` — MAX bot API token.
- `MAX_WEBHOOK_SECRET` — 5–256 characters; use only letters, digits and hyphens.
- `PUBLIC_BASE_URL` — the public HTTPS address of this service.
- `MAX_WEBHOOK_URL` — normally `PUBLIC_BASE_URL + /max/webhook`.
- `FERNET_KEY` — stable encryption key for stored VK tokens.
- `INITIAL_MAX_CHANNEL_IDS` — optional comma-separated channel IDs already containing the bot before webhook setup.

The application derives the MAX webhook URL from `PUBLIC_BASE_URL` if `MAX_WEBHOOK_URL` is omitted.

Generate a Fernet key locally with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Generate a MAX webhook secret with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Do not commit real tokens, database URLs, webhook secrets or encryption keys.

## Deploy on a VPS

Follow the [VPS deployment guide](../deploy/README.md). MAX Webhook requires a public HTTPS endpoint on port 443 and a static public IP address. A sleeping/free web host is not suitable for production.

## MAX channel onboarding

1. A user starts the MAX bot in a private dialog.
2. The user adds the bot as an administrator to each channel, with `read_all_messages`. The bot does not need permission to publish to MAX.
3. MAX sends a `bot_added` event; the service records the channel ID.
4. The user chooses “Проверить каналы”. The service checks that the current MAX user is an administrator of the channel before associating it with their account.

## VK onboarding

1. In each target community, open “Управление” → “Работа с API” → “Ключи доступа”.
2. Create a community access key with the “Стена” permission.
3. In the MAX bot, click “Подключить VK”. The bot sends a one-time HTTPS form link.
4. Paste the community URL and the key into that form. The key is encrypted before it is stored.
5. The bot checks that the key has the `wall` permission and that it belongs to the selected community, without publishing anything during setup.

The first release copies text and adds a link to the original MAX post. It does not upload photo/video files to VK. VK's community key is not allowed to call `photos.getWallUploadServer`; the first real post still needs a controlled end-to-end test after deployment.

## Local development

```bash
cd service
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Set `DATABASE_URL`, `MAX_BOT_TOKEN`, `MAX_WEBHOOK_SECRET`, `PUBLIC_BASE_URL` and `FERNET_KEY` before starting.

A local service is not reachable by MAX Webhook unless it is exposed through a valid public HTTPS endpoint on port 443.
