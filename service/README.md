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

- `DATABASE_URL` — managed PostgreSQL connection string.
- `MAX_BOT_TOKEN` — MAX bot API token.
- `MAX_WEBHOOK_SECRET` — 5–256 characters; use only letters, digits and hyphens.
- `PUBLIC_BASE_URL` — the public HTTPS address of this service.
- `MAX_WEBHOOK_URL` — normally `PUBLIC_BASE_URL + /max/webhook`.
- `FERNET_KEY` — stable encryption key for stored VK tokens.
- `INITIAL_MAX_CHANNEL_IDS` — optional comma-separated channel IDs already containing the bot before webhook setup.

The application derives the VK callback and MAX webhook URLs from `PUBLIC_BASE_URL` if the dedicated variables are omitted.

Generate a Fernet key locally with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Generate a MAX webhook secret with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Do not commit real tokens, database URLs, webhook secrets or encryption keys.

## Deploy on Render

1. Create a managed PostgreSQL database (Neon or another provider) and copy its connection string.
2. Connect this repository to Render and select branch `new-bot`.
3. Select Docker and set the service root directory to `service`.
4. Add the environment variables listed above.
5. Set `PUBLIC_BASE_URL` to the HTTPS Render service URL.
6. Deploy, then check `/health`.
7. On first startup, the service registers its HTTPS endpoint with MAX through `POST /subscriptions`.

MAX requires a public HTTPS Webhook endpoint on port 443 and a response within 30 seconds. Keep one always-on service instance for production; sleeping/free instances are suitable only for temporary tests.

## MAX channel onboarding

1. A user starts the MAX bot in a private dialog.
2. The user adds the bot as an administrator to each channel, with `read_all_messages` and `write`.
3. MAX sends a `bot_added` event; the service records the channel ID.
4. The user chooses “Проверить каналы”. The service checks that the current MAX user is an administrator of the channel before associating it with their account.

## VK onboarding

1. In each target community, open “Управление” → “Работа с API” → “Ключи доступа”.
2. Create a community access key with the “Стена” permission.
3. In the MAX bot, click “Подключить VK”. The bot sends a one-time HTTPS form link.
4. Paste the community URL and the key into that form. The key is encrypted before it is stored.
5. The bot validates the key against VK without creating a post, then shows the connected community in the MAX menu.

The first release copies text and adds a link to the original MAX post. It does not upload photo/video files to VK. The community key cannot call VK's `photos.getWallUploadServer` endpoint.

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
