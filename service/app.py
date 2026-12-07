import os
import re
import json
import time
import secrets
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg
import requests
from psycopg.rows import dict_row
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse

APP_NAME = "MAX → VK Автопостер"
MAX_API = "https://platform-api2.max.ru"
VK_API = "https://api.vk.ru/method"
VK_AUTHORIZE = "https://oauth.vk.com/authorize"
VK_TOKEN_URL = "https://oauth.vk.com/access_token"
VK_VERSION = os.getenv("VK_API_VERSION", "5.199")

DATABASE_URL = os.getenv("DATABASE_URL", "")
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "")
MAX_WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "")
MAX_ROOT_CA_PATH = os.getenv("MAX_ROOT_CA_PATH", "/app/certs/russian_trusted_root_ca.pem")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
INITIAL_MAX_CHANNEL_IDS = os.getenv("INITIAL_MAX_CHANNEL_IDS", "")
VK_APP_ID = os.getenv("VK_APP_ID", "")
VK_APP_SECRET = os.getenv("VK_APP_SECRET", "")
VK_REDIRECT_URI = os.getenv("VK_REDIRECT_URI", "")
FERNET_KEY = os.getenv("FERNET_KEY", "")

cipher = Fernet(FERNET_KEY.encode()) if FERNET_KEY else None
app = FastAPI(title=APP_NAME, version="0.1.0")
worker_started = False
worker_lock = threading.Lock()


def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg.connect(DATABASE_URL.replace("postgres://", "postgresql://", 1),
                           row_factory=dict_row, connect_timeout=10)


def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS app_users (
            max_user_id BIGINT PRIMARY KEY, flow TEXT,
            flow_data JSONB NOT NULL DEFAULT '{}'::jsonb,
            vk_token_enc TEXT, vk_user_id BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE IF NOT EXISTS max_channels (
            chat_id BIGINT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
            is_channel BOOLEAN NOT NULL DEFAULT TRUE, active BOOLEAN NOT NULL DEFAULT TRUE,
            owner_user_id BIGINT REFERENCES app_users(max_user_id),
            added_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE IF NOT EXISTS vk_groups (
            owner_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            group_id BIGINT NOT NULL, name TEXT NOT NULL, screen_name TEXT,
            PRIMARY KEY(owner_user_id, group_id))""",
        """CREATE TABLE IF NOT EXISTS connections (
            id BIGSERIAL PRIMARY KEY,
            owner_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            max_chat_id BIGINT NOT NULL REFERENCES max_channels(chat_id),
            vk_group_id BIGINT NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE,
            UNIQUE(owner_user_id, max_chat_id, vk_group_id))""",
        """CREATE TABLE IF NOT EXISTS webhook_events (
            id BIGSERIAL PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL,
            payload JSONB NOT NULL, status TEXT NOT NULL DEFAULT 'new',
            attempts INTEGER NOT NULL DEFAULT 0, available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_error TEXT)""",
        """CREATE TABLE IF NOT EXISTS processed_posts (
            id BIGSERIAL PRIMARY KEY, connection_id BIGINT NOT NULL REFERENCES connections(id),
            max_mid TEXT NOT NULL, vk_post_id BIGINT, status TEXT NOT NULL DEFAULT 'processing',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(connection_id, max_mid))""",
        """CREATE TABLE IF NOT EXISTS oauth_states (
            state TEXT PRIMARY KEY, max_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id),
            expires_at TIMESTAMPTZ NOT NULL)""",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def max_call(method, path, params=None, body=None):
    if not MAX_BOT_TOKEN:
        raise RuntimeError("MAX_BOT_TOKEN is not configured.")
    verify = MAX_ROOT_CA_PATH if os.path.isfile(MAX_ROOT_CA_PATH) else True
    response = requests.request(method, MAX_API + path,
        headers={"Authorization": MAX_BOT_TOKEN, "Accept": "application/json"},
        params=params, json=body, timeout=25, verify=verify)
    if not response.ok:
        raise RuntimeError(f"MAX API {path}: HTTP {response.status_code} {response.text[:400]}")
    data = response.json() if response.content else {}
    if isinstance(data, dict) and data.get("success") is False:
        raise RuntimeError(data.get("message") or data.get("code") or "MAX API error")
    return data


def vk_call(method, token, params=None):
    payload = dict(params or {})
    payload["v"] = VK_VERSION
    response = requests.post(VK_API + "/" + method,
        headers={"Authorization": "Bearer " + token}, data=payload, timeout=30)
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        err = data["error"]
        raise RuntimeError(f"VK {method}: {err.get('error_msg')} (код {err.get('error_code')})")
    return data.get("response")


def send(user_id, text, buttons=None):
    body = {"text": text, "format": "markdown"}
    if buttons:
        body["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": buttons}}]
    max_call("POST", "/messages", params={"user_id": user_id}, body=body)


def button(text):
    return {"type": "message", "text": text[:128]}


def menu(user_id, hello=False):
    heading = "Привет! Это сервис автопостинга MAX → VK.\n\n" if hello else ""
    buttons = [
        [button("➕ Добавить канал MAX"), button("🔗 Подключить VK")],
        [button("🔀 Создать связку"), button("📋 Мои подключения")],
        [button("❔ Помощь")],
    ]
    send(user_id, heading + "**Подключай каналы MAX и сообщества VK, создавай связки и управляй ими здесь.**", buttons)


def user_row(user_id):
    with db() as conn:
        conn.execute("INSERT INTO app_users(max_user_id) VALUES (%s) ON CONFLICT DO NOTHING", (user_id,))
        conn.commit()
        return conn.execute("SELECT * FROM app_users WHERE max_user_id=%s", (user_id,)).fetchone()


def set_flow(user_id, flow, data=None):
    with db() as conn:
        conn.execute("UPDATE app_users SET flow=%s,flow_data=%s::jsonb WHERE max_user_id=%s",
                     (flow, json.dumps(data or {}, ensure_ascii=False), user_id))
        conn.commit()


def token_encrypt(value):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured; VK token was not stored.")
    return cipher.encrypt(value.encode()).decode()


def token_decrypt(value):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured.")
    return cipher.decrypt(value.encode()).decode()


def channel_admin_check(user_id, chat_id):
    data = max_call("GET", f"/chats/{chat_id}/members/admins")
    return any(str(m.get("user_id")) == str(user_id) and (m.get("is_owner") or m.get("is_admin"))
               for m in data.get("members", []))


def my_channels(user_id):
    with db() as conn:
        rows = conn.execute("SELECT * FROM max_channels WHERE active=TRUE ORDER BY added_at DESC").fetchall()
    result = []
    for row in rows:
        owner = row.get("owner_user_id")
        if owner is not None and int(owner) != user_id:
            continue
        try:
            if channel_admin_check(user_id, int(row["chat_id"])):
                if owner is None:
                    with db() as conn:
                        conn.execute("UPDATE max_channels SET owner_user_id=%s WHERE chat_id=%s AND owner_user_id IS NULL",
                                     (user_id, row["chat_id"]))
                        conn.commit()
                result.append(row)
        except Exception:
            continue
    return result


def show_channels(user_id):
    rows = my_channels(user_id)
    if not rows:
        send(user_id, "Пока не нашла канал. Добавь бота **@se15168925_bot** в канал администратором с правом чтения всех публикаций. Затем вернись и нажми «Проверить каналы». Если бот был добавлен раньше запуска сервиса, его потребуется удалить и добавить заново, чтобы MAX прислал событие подключения.",
             [[button("Проверить каналы")], [button("⬅️ В меню")]])
        return
    buttons = [[button(f"MAX-CHANNEL-{r['chat_id']} · {r['title'] or r['chat_id']}")] for r in rows]
    send(user_id, "Нашла твои каналы MAX. Выбери канал:", buttons)


def show_vk_groups(user_id):
    with db() as conn:
        groups = conn.execute("SELECT * FROM vk_groups WHERE owner_user_id=%s ORDER BY name", (user_id,)).fetchall()
    if not groups:
        send(user_id, "VK подключён, но я не нашла сообществ, где у тебя есть права администратора.")
        return
    buttons = [[button(f"VK-GROUP-{g['group_id']} · {g['name']}")] for g in groups[:40]]
    send(user_id, "Выбери сообщество ВКонтакте:", buttons)


def vk_auth_link(user_id):
    if not (VK_APP_ID and VK_APP_SECRET and VK_REDIRECT_URI):
        raise RuntimeError("На сервере ещё не настроено приложение VK OAuth.")
    state = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute("INSERT INTO oauth_states(state,max_user_id,expires_at) VALUES (%s,%s,%s)",
                     (state, user_id, datetime.now(timezone.utc) + timedelta(minutes=15)))
        conn.commit()
    params = {
        "client_id": VK_APP_ID, "display": "page", "redirect_uri": VK_REDIRECT_URI,
        "scope": "wall,groups,photos,video", "response_type": "code",
        "v": VK_VERSION, "state": state,
    }
    return VK_AUTHORIZE + "?" + urlencode(params)


def handle_vk_callback(code, state):
    with db() as conn:
        row = conn.execute("SELECT * FROM oauth_states WHERE state=%s AND expires_at>now()", (state,)).fetchone()
        if not row:
            raise RuntimeError("Ссылка авторизации устарела. Начни подключение заново в MAX.")
        conn.execute("DELETE FROM oauth_states WHERE state=%s", (state,))
        conn.commit()
    token_response = requests.get(VK_TOKEN_URL, params={
        "client_id": VK_APP_ID, "client_secret": VK_APP_SECRET,
        "redirect_uri": VK_REDIRECT_URI, "code": code,
    }, timeout=30)
    token_response.raise_for_status()
    token_data = token_response.json()
    access_token = token_data.get("access_token")
    if not access_token:
        raise RuntimeError("VK не вернул токен доступа.")
    user_id = int(row["max_user_id"])
    with db() as conn:
        conn.execute("UPDATE app_users SET vk_token_enc=%s WHERE max_user_id=%s",
                     (token_encrypt(access_token), user_id))
        conn.commit()
    groups = vk_call("groups.get", access_token, {"extended": 1, "filter": "admin", "count": 1000})
    for group in (groups or {}).get("items", []):
        with db() as conn:
            conn.execute("""INSERT INTO vk_groups(owner_user_id,group_id,name,screen_name)
                VALUES (%s,%s,%s,%s) ON CONFLICT(owner_user_id,group_id)
                DO UPDATE SET name=EXCLUDED.name,screen_name=EXCLUDED.screen_name""",
                (user_id, int(group["id"]), group.get("name") or str(group["id"]), group.get("screen_name")))
            conn.commit()
    with db() as conn:
        has_groups = conn.execute("SELECT 1 FROM vk_groups WHERE owner_user_id=%s LIMIT 1", (user_id,)).fetchone()
    if has_groups:
        show_vk_groups(user_id)
    else:
        send(user_id, "VK подключён, но не нашла доступных сообществ, где у тебя есть права администратора.")


def create_link(user_id, chat_id, group_id):
    with db() as conn:
        ch = conn.execute("SELECT * FROM max_channels WHERE chat_id=%s AND owner_user_id=%s AND active=TRUE",
                          (chat_id, user_id)).fetchone()
        gr = conn.execute("SELECT * FROM vk_groups WHERE group_id=%s AND owner_user_id=%s",
                          (group_id, user_id)).fetchone()
        if not ch or not gr:
            raise RuntimeError("Канал или сообщество не найдено в твоих подключениях.")
        conn.execute("INSERT INTO connections(owner_user_id,max_chat_id,vk_group_id) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                     (user_id, chat_id, group_id))
        conn.execute("UPDATE app_users SET flow=NULL,flow_data='{}'::jsonb WHERE max_user_id=%s", (user_id,))
        conn.commit()
    send(user_id, f"✅ Связка создана:\n**MAX:** {ch['title']}\n**VK:** {gr['name']}\n\nНовые посты будут отправляться в это сообщество.",
         [[button("🔀 Создать связку"), button("📋 Мои подключения")], [button("⬅️ В меню")]])


def show_connections(user_id):
    with db() as conn:
        rows = conn.execute("""SELECT c.id,c.active,m.title AS source,g.name AS target
            FROM connections c JOIN max_channels m ON m.chat_id=c.max_chat_id
            JOIN vk_groups g ON g.owner_user_id=c.owner_user_id AND g.group_id=c.vk_group_id
            WHERE c.owner_user_id=%s ORDER BY c.id""", (user_id,)).fetchall()
    if not rows:
        send(user_id, "Пока нет связок. Нажми «Создать связку».", [[button("🔀 Создать связку")], [button("⬅️ В меню")]])
        return
    lines, buttons = ["**Твои связки:**"], []
    for r in rows:
        lines.append(f"{r['id']}. **{r['source']} → {r['target']}** — {'включена' if r['active'] else 'на паузе'}")
        buttons.append([button(f"{'Пауза' if r['active'] else 'Включить'} СВЯЗКА {r['id']}")])
    buttons.append([button("🔀 Создать связку"), button("⬅️ В меню")])
    send(user_id, "\n".join(lines), buttons)


def handle_dm(user_id, text):
    user = user_row(user_id)
    text = (text or "").strip()
    if text.lower() in {"/start", "start", "меню", "⬅️ в меню"}:
        menu(user_id, text.lower() == "/start")
    elif text in {"➕ Добавить канал MAX", "Проверить каналы"}:
        show_channels(user_id)
    elif text == "🔗 Подключить VK":
        try:
            url = vk_auth_link(user_id)
            send(user_id, "Нажми кнопку ниже и разреши доступ ВКонтакте. Пароль и токен мне присылать не нужно.",
                 [[{"type": "link", "text": "Подключить VK", "url": url}], [button("⬅️ В меню")]])
        except Exception as exc:
            send(user_id, f"Подключение VK пока не настроено на сервере: {str(exc)}")
    elif text == "🔀 Создать связку":
        with db() as conn:
            channels = conn.execute("SELECT * FROM max_channels WHERE owner_user_id=%s AND active=TRUE", (user_id,)).fetchall()
            groups = conn.execute("SELECT * FROM vk_groups WHERE owner_user_id=%s", (user_id,)).fetchall()
        if not channels:
            send(user_id, "Сначала подключи канал MAX.", [[button("➕ Добавить канал MAX")]])
        elif not groups:
            send(user_id, "Сначала подключи ВКонтакте.", [[button("🔗 Подключить VK")]])
        else:
            with db() as conn:
                conn.execute("UPDATE app_users SET flow='choose_vk_group',flow_data='{}'::jsonb WHERE max_user_id=%s", (user_id,))
                conn.commit()
            send(user_id, "Выбери исходный канал MAX:",
                 [[button(f"MAX-CHANNEL-{c['chat_id']} · {c['title']}")] for c in channels])
    elif text == "📋 Мои подключения":
        show_connections(user_id)
    elif text == "❔ Помощь":
        send(user_id, "1. Добавь бота в канал MAX администратором с правом чтения всех публикаций.\n2. Подключи VK через кнопку OAuth.\n3. Создай связку MAX → VK.\n\nМожно подключить несколько каналов и сообществ.",
             [[button("➕ Добавить канал MAX"), button("🔗 Подключить VK")], [button("⬅️ В меню")]])
    elif text.startswith("MAX-CHANNEL-"):
        chat_id = int(text.split("-", 2)[2].split(" · ", 1)[0])
        try:
            if not channel_admin_check(user_id, chat_id):
                send(user_id, "Не вижу твой аккаунт среди администраторов этого канала.")
                return
            with db() as conn:
                ch = conn.execute("SELECT * FROM max_channels WHERE chat_id=%s", (chat_id,)).fetchone()
                if not ch:
                    send(user_id, "Событие подключения ещё не пришло. Удали бота из администраторов и добавь его снова.")
                    return
                owner = ch.get("owner_user_id")
                if owner is not None and int(owner) != user_id:
                    send(user_id, "Этот канал уже подключён к другому аккаунту.")
                    return
                conn.execute("UPDATE max_channels SET owner_user_id=%s WHERE chat_id=%s", (user_id, chat_id))
                state = conn.execute("SELECT flow,flow_data FROM app_users WHERE max_user_id=%s", (user_id,)).fetchone()
                conn.commit()
            flow = state.get("flow") if state else None
            flow_data = state.get("flow_data") or {} if state else {}
            if flow == "choose_source" and flow_data.get("vk_group_id"):
                create_link(user_id, chat_id, int(flow_data["vk_group_id"]))
            else:
                with db() as conn:
                    conn.execute("UPDATE app_users SET flow='choose_vk_group',flow_data=%s::jsonb WHERE max_user_id=%s",
                                 (json.dumps({"max_chat_id": chat_id}), user_id))
                    groups = conn.execute("SELECT * FROM vk_groups WHERE owner_user_id=%s ORDER BY name", (user_id,)).fetchall()
                    conn.commit()
                if not groups:
                    send(user_id, "Сначала подключи VK.", [[button("🔗 Подключить VK")]])
                else:
                    send(user_id, "Теперь выбери сообщество VK:",
                         [[button(f"VK-GROUP-{g['group_id']} · {g['name']}")] for g in groups[:40]])
        except Exception as exc:
            send(user_id, f"Не удалось подключить канал: {str(exc)}")
    elif text.startswith("VK-GROUP-"):
        group_id = int(text.split("-", 2)[2].split(" · ", 1)[0])
        state = get_user_flow(user_id)
        flow_data = state.get("flow_data") or {}
        if state.get("flow") == "choose_vk_group" and flow_data.get("max_chat_id"):
            create_link(user_id, int(flow_data["max_chat_id"]), group_id)
        else:
            with db() as conn:
                conn.execute("UPDATE app_users SET flow='choose_source',flow_data=%s::jsonb WHERE max_user_id=%s",
                             (json.dumps({"vk_group_id": group_id}), user_id))
                channels = conn.execute("SELECT * FROM max_channels WHERE owner_user_id=%s AND active=TRUE", (user_id,)).fetchall()
                conn.commit()
            if channels:
                send(user_id, "Теперь выбери канал MAX:",
                     [[button(f"MAX-CHANNEL-{c['chat_id']} · {c['title']}")] for c in channels])
            else:
                send(user_id, "Сначала подключи канал MAX.", [[button("➕ Добавить канал MAX")]])
    elif re.match(r"(Пауза|Включить) СВЯЗКА \d+", text):
        active = text.startswith("Включить")
        connection_id = int(text.rsplit(" ", 1)[1])
        with db() as conn:
            conn.execute("UPDATE connections SET active=%s WHERE id=%s AND owner_user_id=%s",
                         (active, connection_id, user_id))
            conn.commit()
        show_connections(user_id)
    else:
        menu(user_id)


def publish_photo(token, group_id, photo_url):
    image = requests.get(photo_url, timeout=45)
    image.raise_for_status()
    content_type = image.headers.get("content-type", "image/jpeg").split(";", 1)[0]
    upload = vk_call("photos.getWallUploadServer", token, {"group_id": group_id})
    result = requests.post(upload["upload_url"],
        files={"photo": ("max-image.jpg", image.content, content_type)}, timeout=90)
    result.raise_for_status()
    data = result.json()
    saved = vk_call("photos.saveWallPhoto", token, {
        "group_id": group_id, "photo": json.dumps(data.get("photo"), ensure_ascii=False),
        "server": data.get("server"), "hash": data.get("hash")})
    p = saved[0]
    return f"photo{p['owner_id']}_{p['id']}"


def publish_post(connection, message):
    body = message.get("body") or {}
    mid = str(body.get("mid") or "")
    if not mid:
        return
    with db() as conn:
        prior = conn.execute("SELECT status FROM processed_posts WHERE connection_id=%s AND max_mid=%s",
                             (connection["id"], mid)).fetchone()
        if prior and prior["status"] == "posted":
            return
        conn.execute("INSERT INTO processed_posts(connection_id,max_mid,status) VALUES (%s,%s,'processing') ON CONFLICT DO NOTHING",
                     (connection["id"], mid))
        conn.commit()

    user = user_row(int(connection["owner_user_id"]))
    token = token_decrypt(user["vk_token_enc"])
    text = (body.get("text") or "").strip() or "Новая публикация в канале MAX."
    source_url = message.get("url") or ""
    vk_attachments = []
    notes = []
    for attachment in body.get("attachments") or []:
        kind = attachment.get("type")
        payload = attachment.get("payload") or {}
        if kind == "image" and payload.get("url"):
            try:
                vk_attachments.append(publish_photo(token, int(connection["vk_group_id"]), payload["url"]))
            except Exception:
                notes.append("Фотографию не удалось перенести автоматически")
        elif kind == "video":
            notes.append("Видео доступно в оригинальной публикации MAX")
    if notes:
        text += "\n\n" + "\n".join(notes)
    if source_url:
        text += "\n\nОригинал в MAX: " + source_url
    guid = hashlib.sha256(f"maxvk:{connection['id']}:{mid}".encode()).hexdigest()[:32]
    params = {"owner_id": -int(connection["vk_group_id"]), "from_group": 1,
              "message": text[:15000], "guid": guid}
    if vk_attachments:
        params["attachments"] = ",".join(vk_attachments)
    result = vk_call("wall.post", token, params)
    with db() as conn:
        conn.execute("UPDATE processed_posts SET vk_post_id=%s,status='posted',updated_at=now() WHERE connection_id=%s AND max_mid=%s",
                     (int(result["post_id"]), connection["id"], mid))
        conn.commit()


def get_user_flow(user_id):
    with db() as conn:
        return conn.execute("SELECT flow,flow_data FROM app_users WHERE max_user_id=%s", (user_id,)).fetchone()


def process_update(update):
    kind = update.get("update_type")
    if kind == "bot_added":
        chat_id = update.get("chat_id")
        if chat_id is not None:
            title = f"Канал {chat_id}"
            try:
                title = max_call("GET", f"/chats/{chat_id}").get("title") or title
            except Exception:
                pass
            with db() as conn:
                conn.execute("""INSERT INTO max_channels(chat_id,title,is_channel,active)
                    VALUES (%s,%s,%s,TRUE) ON CONFLICT(chat_id)
                    DO UPDATE SET title=EXCLUDED.title,active=TRUE""",
                    (int(chat_id), title, bool(update.get("is_channel", True))))
                conn.commit()
        return
    if kind == "bot_removed":
        chat_id = update.get("chat_id")
        if chat_id is not None:
            with db() as conn:
                conn.execute("UPDATE max_channels SET active=FALSE WHERE chat_id=%s", (int(chat_id),))
                conn.execute("UPDATE connections SET active=FALSE WHERE max_chat_id=%s", (int(chat_id),))
                conn.commit()
        return
    if kind == "bot_started":
        user = update.get("user") or {}
        user_id = user.get("user_id") or user.get("id")
        if user_id:
            user_row(int(user_id))
            menu(int(user_id), True)
        return
    if kind == "message_created":
        message = update.get("message") or {}
        recipient = message.get("recipient") or {}
        chat_id = recipient.get("chat_id") or update.get("chat_id")
        if chat_id is not None:
            with db() as conn:
                rows = conn.execute("""SELECT c.id,c.owner_user_id,c.vk_group_id
                    FROM connections c WHERE c.max_chat_id=%s AND c.active=TRUE""", (int(chat_id),)).fetchall()
            for row in rows:
                try:
                    publish_post(row, message)
                except Exception:
                    # Keep the MAX event retryable; idempotency is tracked per connection/post.
                    raise
            return
        sender = message.get("sender") or {}
        user_id = sender.get("user_id") or sender.get("id")
        text = (message.get("body") or {}).get("text") or ""
        if user_id:
            handle_dm(int(user_id), text)


def process_one_event():
    with db() as conn:
        job = conn.execute("""SELECT * FROM webhook_events
            WHERE status IN ('new','retry') AND available_at<=now()
            ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not job:
            return False
        conn.execute("UPDATE webhook_events SET status='processing',attempts=attempts+1 WHERE id=%s", (job["id"],))
        conn.commit()
    try:
        process_update(job["payload"])
        with db() as conn:
            conn.execute("UPDATE webhook_events SET status='done',last_error=NULL WHERE id=%s", (job["id"],))
            conn.commit()
    except Exception as exc:
        attempts = int(job["attempts"]) + 1
        status = "failed" if attempts >= 10 else "retry"
        delay = min(3600, 15 * (2 ** min(attempts, 8)))
        with db() as conn:
            conn.execute("""UPDATE webhook_events SET status=%s,last_error=%s,
                available_at=now()+(%s || ' seconds')::interval WHERE id=%s""",
                (status, str(exc)[:800], delay, job["id"]))
            conn.commit()
    return True


def worker_loop():
    while True:
        try:
            if not process_one_event():
                time.sleep(1)
        except Exception:
            time.sleep(3)


def register_webhook():
    if not (MAX_WEBHOOK_URL and MAX_WEBHOOK_SECRET and MAX_BOT_TOKEN):
        return
    max_call("POST", "/subscriptions", body={
        "url": MAX_WEBHOOK_URL,
        "update_types": ["bot_added", "bot_removed", "bot_started", "message_created", "bot_admin_permissions_changed"],
        "secret": MAX_WEBHOOK_SECRET})


def seed_existing_channels():
    for value in [x.strip() for x in INITIAL_MAX_CHANNEL_IDS.split(",") if x.strip()]:
        try:
            chat_id = int(value)
            info = max_call("GET", f"/chats/{chat_id}")
            with db() as conn:
                conn.execute("""INSERT INTO max_channels(chat_id,title,is_channel,active)
                    VALUES (%s,%s,TRUE,TRUE) ON CONFLICT(chat_id)
                    DO UPDATE SET title=EXCLUDED.title,active=TRUE""",
                    (chat_id, info.get("title") or f"Канал {chat_id}"))
                conn.commit()
        except Exception:
            continue


@app.on_event("startup")
def startup():
    global worker_started
    init_db()
    seed_existing_channels()
    register_webhook()
    with worker_lock:
        if not worker_started:
            threading.Thread(target=worker_loop, daemon=True, name="max-vk-worker").start()
            worker_started = True


@app.get("/")
def home():
    return {"service": APP_NAME, "status": "running", "health": "/health"}


@app.get("/health")
def health():
    return {"ok": True, "service": APP_NAME, "version": "0.1.0"}


@app.post("/max/webhook")
async def max_webhook(request: Request):
    if not MAX_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")
    supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
    if not secrets.compare_digest(supplied, MAX_WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="Invalid webhook secret.")
    payload = await request.json()
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with db() as conn:
        conn.execute("""INSERT INTO webhook_events(fingerprint,payload)
            VALUES (%s,%s::jsonb) ON CONFLICT(fingerprint) DO NOTHING""",
            (fingerprint, json.dumps(payload, ensure_ascii=False)))
        conn.commit()
    return JSONResponse({"ok": True})


@app.get("/vk/callback")
def vk_callback(code: str | None = None, state: str | None = None, error: str | None = None):
    if error:
        return HTMLResponse("<h2>Авторизация VK отменена</h2><p>Вернись в MAX и повтори подключение, если нужно.</p>")
    if not code or not state:
        raise HTTPException(status_code=400, detail="VK did not return OAuth code/state.")
    try:
        with db() as conn:
            row = conn.execute("SELECT * FROM oauth_states WHERE state=%s AND expires_at>now()", (state,)).fetchone()
            if not row:
                raise RuntimeError("Ссылка устарела. Начни подключение VK заново в MAX.")
            conn.execute("DELETE FROM oauth_states WHERE state=%s", (state,))
            conn.commit()
        response = requests.get(VK_TOKEN_URL, params={
            "client_id": VK_APP_ID, "client_secret": VK_APP_SECRET,
            "redirect_uri": VK_REDIRECT_URI, "code": code}, timeout=30)
        response.raise_for_status()
        token_data = response.json()
        access = token_data.get("access_token")
        if not access:
            raise RuntimeError("VK не вернул access_token.")
        user_id = int(row["max_user_id"])
        with db() as conn:
            conn.execute("UPDATE app_users SET vk_token_enc=%s WHERE max_user_id=%s",
                         (token_encrypt(access), user_id))
            conn.commit()
        groups = vk_call("groups.get", access, {"extended": 1, "filter": "admin", "count": 1000})
        for group in (groups or {}).get("items", []):
            with db() as conn:
                conn.execute("""INSERT INTO vk_groups(owner_user_id,group_id,name,screen_name)
                    VALUES (%s,%s,%s,%s) ON CONFLICT(owner_user_id,group_id)
                    DO UPDATE SET name=EXCLUDED.name,screen_name=EXCLUDED.screen_name""",
                    (user_id, int(group["id"]), group.get("name") or str(group["id"]), group.get("screen_name")))
                conn.commit()
        with db() as conn:
            any_group = conn.execute("SELECT 1 FROM vk_groups WHERE owner_user_id=%s LIMIT 1", (user_id,)).fetchone()
        if any_group:
            show_vk_groups(user_id)
        else:
            send(user_id, "VK подключён, но я не нашла сообществ, где у тебя есть права администратора.")
    except Exception as exc:
        return HTMLResponse(f"<h2>Не удалось подключить VK</h2><p>{str(exc)[:500]}</p><p>Вернись в MAX и попробуй снова.</p>", status_code=400)
    return HTMLResponse("<h2>ВКонтакте подключён ✅</h2><p>Вернись в MAX: бот отправил список сообществ.</p>")
