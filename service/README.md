# MAX → VK Autoposter

Multi-user service: each MAX user can connect MAX channels and VK communities, create independent MAX → VK links, pause links and view publication history.

## Features in this first version

- MAX chat bot menu (no separate mini-app required).
- Multiple MAX channels and multiple VK communities per user.
- VK ID OAuth 2.1 / PKCE authorization. User passwords and access tokens are never sent to the MAX bot chat.
- Encrypted VK access and refresh tokens in PostgreSQL.
- MAX Webhook receiver with shared-secret validation and an event queue.
- Per-link duplicate protection.
- Text posts and photo attachments are copied to VK; a video post keeps a link to the original MAX post in this first release.
- Link pause/resume and publication history.

## Runtime configuration

Required environment variables:

- `DATABASE_URL` — managed PostgreSQL connection string.
- `MAX_BOT_TOKEN` — MAX bot API token.
- `MAX_WEBHOOK_SECRET` — 5–256 characters; use only letters, digits and hyphens.
- `PUBLIC_BASE_URL` — the public HTTPS address of this service.
- `MAX_WEBHOOK_URL` — normally `PUBLIC_BASE_URL + /max/webhook`.
- `VK_APP_ID` — VK ID application identifier.
- `VK_REDIRECT_URI` — must exactly match the redirect URI in the VK ID app.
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
6. In VK ID settings, register exactly `https://YOUR-SERVICE/vk/callback` as the redirect URI.
7. Deploy, then check `/health`.
8. On first startup, the service registers its HTTPS endpoint with MAX through `POST /subscriptions`.

MAX requires a public HTTPS Webhook endpoint on port 443 and a response within 30 seconds. Keep one always-on service instance for production; sleeping/free instances are suitable only for temporary tests.

## MAX channel onboarding

1. A user starts the MAX bot in a private dialog.
2. The user adds the bot as an administrator to each channel, with `read_all_messages` and `write`.
3. MAX sends a `bot_added` event; the service records the channel ID.
4. The user chooses “Проверить каналы”. The service checks that the current MAX user is an administrator of the channel before associating it with their account.

## VK onboarding

Each user connects their own VK account through VK ID. The service uses the resulting user access token for community discovery and `wall.post`. The user chooses communities where they have administrative rights.

## Local development

```bash
cd service
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app:app --reload --port 8000
```

Set `DATABASE_URL`, `MAX_BOT_TOKEN`, `MAX_WEBHOOK_SECRET`, `PUBLIC_BASE_URL`, `VK_APP_ID`, `VK_REDIRECT_URI` and `FERNET_KEY` before starting.

A local service is not reachable by MAX Webhook unless it is exposed through a valid public HTTPS endpoint on port 443.
