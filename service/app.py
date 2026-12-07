import os
import re
import json
import time
import logging
import secrets
import hashlib
import base64
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg
import requests
from psycopg.rows import dict_row
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

APP_NAME = "Автопостинг MAX → VK"
MAX_API = "https://platform-api2.max.ru"
VK_API = "https://api.vk.ru/method"
VKID_AUTHORIZE = "https://id.vk.ru/authorize"
VKID_TOKEN = "https://id.vk.ru/oauth2/auth"
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.199")

DATABASE_URL = os.getenv("DATABASE_URL", "")
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
MAX_WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "") or (PUBLIC_BASE_URL + "/max/webhook" if PUBLIC_BASE_URL else "")
MAX_ROOT_CA_PATH = os.getenv("MAX_ROOT_CA_PATH", "/app/certs/russian_trusted_root_ca.pem")
INITIAL_MAX_CHANNEL_IDS = os.getenv("INITIAL_MAX_CHANNEL_IDS", "")
VK_APP_ID = os.getenv("VK_APP_ID", "")
VK_REDIRECT_URI = os.getenv("VK_REDIRECT_URI", "") or (PUBLIC_BASE_URL + "/vk/callback" if PUBLIC_BASE_URL else "")
FERNET_KEY = os.getenv("FERNET_KEY", "")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("max-vk-autoposter")

cipher = Fernet(FERNET_KEY.encode()) if FERNET_KEY else None
app = FastAPI(title=APP_NAME, version="0.2.0")
worker_started = False
worker_lock = threading.Lock()


def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")
    url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=10)


def init_db():
    statements = [
        """CREATE TABLE IF NOT EXISTS app_users (
            max_user_id BIGINT PRIMARY KEY,
            flow TEXT,
            flow_data JSONB NOT NULL DEFAULT '{}'::jsonb,
            vk_access_token_enc TEXT,
            vk_refresh_token_enc TEXT,
            vk_device_id_enc TEXT,
            vk_user_id BIGINT,
            vk_expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE IF NOT EXISTS max_channels (
            chat_id BIGINT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT '',
            is_channel BOOLEAN NOT NULL DEFAULT TRUE,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            added_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE IF NOT EXISTS user_channels (
            max_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            chat_id BIGINT NOT NULL REFERENCES max_channels(chat_id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY(max_user_id, chat_id))""",
        """CREATE TABLE IF NOT EXISTS vk_groups (
            owner_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            group_id BIGINT NOT NULL,
            name TEXT NOT NULL,
            screen_name TEXT,
            PRIMARY KEY(owner_user_id, group_id))""",
        """CREATE TABLE IF NOT EXISTS connections (
            id BIGSERIAL PRIMARY KEY,
            owner_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            max_chat_id BIGINT NOT NULL REFERENCES max_channels(chat_id),
            vk_group_id BIGINT NOT NULL,
            active BOOLEAN NOT NULL DEFAULT TRUE,
            UNIQUE(owner_user_id, max_chat_id, vk_group_id))""",
        """CREATE TABLE IF NOT EXISTS webhook_events (
            id BIGSERIAL PRIMARY KEY,
            fingerprint TEXT UNIQUE NOT NULL,
            payload JSONB NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            attempts INTEGER NOT NULL DEFAULT 0,
            available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            processing_started_at TIMESTAMPTZ,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        """CREATE TABLE IF NOT EXISTS processed_posts (
            id BIGSERIAL PRIMARY KEY,
            connection_id BIGINT NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
            max_mid TEXT NOT NULL,
            vk_post_id BIGINT,
            status TEXT NOT NULL DEFAULT 'processing',
            attempts INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(connection_id, max_mid))""",
        """CREATE TABLE IF NOT EXISTS oauth_states (
            state TEXT PRIMARY KEY,
            max_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            verifier_enc TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL)""",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "ALTER TABLE webhook_events ADD COLUMN IF NOT EXISTS processing_started_at TIMESTAMPTZ"
        )
        conn.commit()


def encrypt(value):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured; secret was not stored.")
    return cipher.encrypt(value.encode()).decode()


def decrypt(value):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured.")
    return cipher.decrypt(value.encode()).decode()


def max_call(method, path, params=None, body=None):
    if not MAX_BOT_TOKEN:
        raise RuntimeError("MAX_BOT_TOKEN is not configured.")
    verify = MAX_ROOT_CA_PATH if os.path.isfile(MAX_ROOT_CA_PATH) else True
    response = requests.request(
        method, MAX_API + path,
        headers={"Authorization": MAX_BOT_TOKEN, "Accept": "application/json"},
        params=params, json=body, timeout=25, verify=verify,
    )
    if not response.ok:
        raise RuntimeError(f"MAX API {path}: HTTP {response.status_code}")
    data = response.json() if response.content else {}
    if isinstance(data, dict) and data.get("success") is False:
        raise RuntimeError(data.get("message") or data.get("code") or "MAX API error")
    return data


def vk_api_call(method, access_token, params=None):
    payload = dict(params or {})
    payload["v"] = VK_API_VERSION
    response = requests.post(
        VK_API + "/" + method,
        headers={"Authorization": "Bearer " + access_token},
        data=payload, timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        error = data["error"]
        raise RuntimeError(
            f"VK API {method}: {error.get('error_msg', 'ошибка')} "
            f"(код {error.get('error_code')})"
        )
    return data.get("response")


def vk_token_for_user(user_id):
    with db() as conn:
        user = conn.execute(
            """SELECT vk_access_token_enc,vk_refresh_token_enc,vk_device_id_enc,
                      vk_expires_at
               FROM app_users WHERE max_user_id=%s""",
            (user_id,),
        ).fetchone()
    if not user or not user.get("vk_access_token_enc"):
        raise RuntimeError("Подключи ВКонтакте через меню бота.")
    expires = user.get("vk_expires_at")
    if expires and expires > datetime.now(timezone.utc) + timedelta(minutes=5):
        return decrypt(user["vk_access_token_enc"])

    refresh_enc = user.get("vk_refresh_token_enc")
    device_enc = user.get("vk_device_id_enc")
    if not refresh_enc or not device_enc or not VK_APP_ID or not VK_REDIRECT_URI:
        raise RuntimeError("Срок авторизации VK истёк. Подключи ВКонтакте заново.")
    refresh_token = decrypt(refresh_enc)
    device_id = decrypt(device_enc)
    state = secrets.token_urlsafe(24)
    params = {
        "grant_type": "refresh_token",
        "client_id": VK_APP_ID,
        "redirect_uri": VK_REDIRECT_URI,
        "device_id": device_id,
        "state": state,
    }
    response = requests.post(
        VKID_TOKEN, params=params, data={"refresh_token": refresh_token}, timeout=30
    )
    response.raise_for_status()
    result = response.json()
    new_access = result.get("access_token")
    if not new_access:
        raise RuntimeError("VK не вернул новый ключ доступа. Подключи VK заново.")
    new_refresh = result.get("refresh_token") or refresh_token
    expires_in = int(result.get("expires_in") or 3600)
    with db() as conn:
        conn.execute(
            """UPDATE app_users SET vk_access_token_enc=%s,
                 vk_refresh_token_enc=%s,vk_expires_at=%s
               WHERE max_user_id=%s""",
            (encrypt(new_access), encrypt(new_refresh),
             datetime.now(timezone.utc) + timedelta(seconds=expires_in), user_id),
        )
        conn.commit()
    return new_access


def send(user_id, text, buttons=None):
    body = {"text": text, "format": "markdown"}
    if buttons:
        body["attachments"] = [
            {"type": "inline_keyboard", "payload": {"buttons": buttons}}
        ]
    max_call("POST", "/messages", params={"user_id": user_id}, body=body)


def message_button(text):
    return {"type": "message", "text": text[:128]}


def menu(user_id, welcome=False):
    heading = "Привет! Это сервис автопостинга MAX → VK.\n\n" if welcome else ""
    buttons = [
        [message_button("➕ Добавить канал MAX"), message_button("🔗 Подключить VK")],
        [message_button("🔀 Создать связку"), message_button("📋 Мои подключения")],
        [message_button("🕘 История публикаций"), message_button("❔ Помощь")],
    ]
    send(user_id, heading + "**Подключай каналы MAX и сообщества VK, создавай связки и управляй ими здесь.**", buttons)


def user_row(user_id):
    with db() as conn:
        conn.execute(
            "INSERT INTO app_users(max_user_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (user_id,),
        )
        conn.commit()
        return conn.execute(
            "SELECT * FROM app_users WHERE max_user_id=%s", (user_id,)
        ).fetchone()


def set_flow(user_id, flow, data=None):
    with db() as conn:
        conn.execute(
            "UPDATE app_users SET flow=%s,flow_data=%s::jsonb WHERE max_user_id=%s",
            (flow, json.dumps(data or {}, ensure_ascii=False), user_id),
        )
        conn.commit()


def get_user_flow(user_id):
    with db() as conn:
        return conn.execute(
            "SELECT flow,flow_data FROM app_users WHERE max_user_id=%s", (user_id,)
        ).fetchone()


def channel_admin_check(user_id, chat_id):
    data = max_call("GET", f"/chats/{chat_id}/members/admins")
    return any(
        str(member.get("user_id")) == str(user_id)
        and bool(member.get("is_owner") or member.get("is_admin"))
        for member in data.get("members", [])
    )


def my_channels(user_id):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM max_channels WHERE active=TRUE AND is_channel=TRUE ORDER BY added_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        try:
            if channel_admin_check(user_id, int(row["chat_id"])):
                with db() as conn:
                    conn.execute(
                        """INSERT INTO user_channels(max_user_id,chat_id)
                           VALUES (%s,%s) ON CONFLICT DO NOTHING""",
                        (user_id, row["chat_id"]),
                    )
                    conn.commit()
                result.append(row)
        except Exception:
            # The user may not be an administrator of this channel.
            continue
    return result


def show_channels(user_id):
    channels = my_channels(user_id)
    if not channels:
        send(
            user_id,
            "Чтобы подключить канал:\n"
            "1. Добавь бота **@se15168925_bot** в канал администратором.\n"
            "2. Дай ему право читать публикации.\n"
            "3. Вернись сюда и нажми «Проверить каналы».\n\n"
            "Если бот был добавлен до запуска сервиса, он уже может быть в списке.",
            [[message_button("Проверить каналы")], [message_button("⬅️ В меню")]],
        )
        return
    buttons = [
        [message_button(f"MAX-CHANNEL-{row['chat_id']} · {row['title'] or row['chat_id']}")]
        for row in channels
    ]
    send(user_id, "Нашла каналы, где ты администратор. Выбери нужный:", buttons)


def show_vk_groups(user_id):
    with db() as conn:
        groups = conn.execute(
            "SELECT * FROM vk_groups WHERE owner_user_id=%s ORDER BY name",
            (user_id,),
        ).fetchall()
    if not groups:
        send(user_id, "VK подключён, но не нашла сообщества, где у тебя есть права администратора.")
        return
    buttons = [
        [message_button(f"VK-GROUP-{group['group_id']} · {group['name']}")]
        for group in groups[:40]
    ]
    send(user_id, "Выбери сообщество ВКонтакте:", buttons)


def vk_auth_link(user_id):
    if not VK_APP_ID or not VK_REDIRECT_URI:
        raise RuntimeError("VK ID ещё не настроен на сервере.")
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    with db() as conn:
        conn.execute(
            """INSERT INTO oauth_states(state,max_user_id,verifier_enc,expires_at)
               VALUES (%s,%s,%s,%s)""",
            (state, user_id, encrypt(verifier),
             datetime.now(timezone.utc) + timedelta(minutes=15)),
        )
        conn.commit()
    params = {
        "response_type": "code",
        "client_id": VK_APP_ID,
        "redirect_uri": VK_REDIRECT_URI,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "vkid.personal_info wall groups photos video",
    }
    return VKID_AUTHORIZE + "?" + urlencode(params)


def complete_vk_oauth(code, state, device_id):
    if not (code and state and device_id):
        raise RuntimeError("VK не вернул все параметры авторизации.")
    with db() as conn:
        oauth = conn.execute(
            "SELECT * FROM oauth_states WHERE state=%s AND expires_at>now()",
            (state,),
        ).fetchone()
        if not oauth:
            raise RuntimeError("Ссылка авторизации устарела. Начни подключение заново в MAX.")
        conn.execute("DELETE FROM oauth_states WHERE state=%s", (state,))
        conn.commit()

    verifier = decrypt(oauth["verifier_enc"])
    params = {
        "grant_type": "authorization_code",
        "client_id": VK_APP_ID,
        "redirect_uri": VK_REDIRECT_URI,
        "code_verifier": verifier,
        "device_id": device_id,
        "state": state,
    }
    response = requests.post(
        VKID_TOKEN, params=params, data={"code": code}, timeout=30
    )
    response.raise_for_status()
    token_data = response.json()
    if token_data.get("state") and token_data["state"] != state:
        raise RuntimeError("VK вернул другой state. Начни подключение заново.")
    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")
    if not access_token or not refresh_token:
        raise RuntimeError("VK ID не вернул пару access/refresh token.")
    expires_in = int(token_data.get("expires_in") or 3600)
    user_id = int(oauth["max_user_id"])

    with db() as conn:
        conn.execute(
            """UPDATE app_users SET vk_access_token_enc=%s,
                 vk_refresh_token_enc=%s,vk_device_id_enc=%s,
                 vk_user_id=%s,vk_expires_at=%s
               WHERE max_user_id=%s""",
            (encrypt(access_token), encrypt(refresh_token), encrypt(device_id),
             token_data.get("user_id"), datetime.now(timezone.utc) + timedelta(seconds=expires_in),
             user_id),
        )
        conn.commit()

    groups = vk_api_call(
        "groups.get", access_token,
        {"extended": 1, "filter": "admin", "count": 1000},
    )
    items = groups.get("items", []) if isinstance(groups, dict) else []
    for group in items:
        with db() as conn:
            conn.execute(
                """INSERT INTO vk_groups(owner_user_id,group_id,name,screen_name)
                   VALUES (%s,%s,%s,%s)
                   ON CONFLICT(owner_user_id,group_id)
                   DO UPDATE SET name=EXCLUDED.name,screen_name=EXCLUDED.screen_name""",
                (user_id, int(group["id"]), group.get("name") or str(group["id"]),
                 group.get("screen_name")),
            )
            conn.commit()
    if items:
        show_vk_groups(user_id)
    else:
        send(user_id, "VK подключён, но не нашла сообществ, где у тебя есть права администратора.")


def create_link(user_id, chat_id, group_id):
    with db() as conn:
        channel = conn.execute(
            """SELECT m.* FROM max_channels m
               JOIN user_channels u ON u.chat_id=m.chat_id
               WHERE m.chat_id=%s AND u.max_user_id=%s AND m.active=TRUE""",
            (chat_id, user_id),
        ).fetchone()
        group = conn.execute(
            "SELECT * FROM vk_groups WHERE group_id=%s AND owner_user_id=%s",
            (group_id, user_id),
        ).fetchone()
        if not channel or not group:
            raise RuntimeError("Канал или сообщество не найдено в твоих подключениях.")
        conn.execute(
            """INSERT INTO connections(owner_user_id,max_chat_id,vk_group_id)
               VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
            (user_id, chat_id, group_id),
        )
        conn.execute(
            "UPDATE app_users SET flow=NULL,flow_data='{}'::jsonb WHERE max_user_id=%s",
            (user_id,),
        )
        conn.commit()
    send(
        user_id,
        f"✅ Связка создана:\n**MAX:** {channel['title']}\n**VK:** {group['name']}\n\n"
        "Новые публикации будут автоматически переноситься в это сообщество.",
        [[message_button("🔀 Создать связку"), message_button("📋 Мои подключения")],
         [message_button("⬅️ В меню")]],
    )


def show_connections(user_id):
    with db() as conn:
        rows = conn.execute(
            """SELECT c.id,c.active,m.title AS source,g.name AS target
               FROM connections c
               JOIN max_channels m ON m.chat_id=c.max_chat_id
               JOIN vk_groups g ON g.owner_user_id=c.owner_user_id AND g.group_id=c.vk_group_id
               WHERE c.owner_user_id=%s ORDER BY c.id""",
            (user_id,),
        ).fetchall()
    if not rows:
        send(user_id, "Пока нет связок. Нажми «Создать связку».",
             [[message_button("🔀 Создать связку")], [message_button("⬅️ В меню")]])
        return
    lines = ["**Твои связки:**"]
    buttons = []
    for row in rows:
        state = "включена" if row["active"] else "на паузе"
        lines.append(f"{row['id']}. **{row['source']} → {row['target']}** — {state}")
        action = "ПАУЗА" if row["active"] else "ВКЛЮЧИТЬ"
        buttons.append([message_button(f"{action} СВЯЗКА {row['id']}")])
        buttons.append([message_button(f"УДАЛИТЬ СВЯЗКУ {row['id']}")])
    buttons.append([message_button("🔀 Создать связку"), message_button("⬅️ В меню")])
    send(user_id, "\n".join(lines), buttons)


def show_history(user_id):
    with db() as conn:
        rows = conn.execute(
            """SELECT p.max_mid,p.vk_post_id,p.status,p.updated_at,
                      m.title AS source,g.name AS target
               FROM processed_posts p
               JOIN connections c ON c.id=p.connection_id
               JOIN max_channels m ON m.chat_id=c.max_chat_id
               JOIN vk_groups g ON g.owner_user_id=c.owner_user_id AND g.group_id=c.vk_group_id
               WHERE c.owner_user_id=%s
               ORDER BY p.updated_at DESC LIMIT 10""",
            (user_id,),
        ).fetchall()
    if not rows:
        send(user_id, "Пока публикаций нет. Когда появится новая запись, она отобразится здесь.",
             [[message_button("⬅️ В меню")]])
        return
    lines = ["**Последние публикации:**"]
    for row in rows:
        status = {"posted": "✅ опубликовано", "failed": "⚠️ ошибка",
                  "retry": "🔁 повторная попытка", "processing": "⏳ в обработке"}.get(row["status"], row["status"])
        lines.append(f"• {row['source']} → {row['target']}: {status}")
        if row.get("vk_post_id"):
            lines.append(f"  ID записи VK: {row['vk_post_id']}")
    send(user_id, "\n".join(lines), [[message_button("⬅️ В меню")]])


def handle_dm(user_id, text):
    user_row(user_id)
    text = (text or "").strip()
    if text.lower() in {"/start", "start", "меню", "⬅️ в меню"}:
        menu(user_id, text.lower() == "/start")
    elif text in {"➕ Добавить канал MAX", "Проверить каналы"}:
        show_channels(user_id)
    elif text == "🔗 Подключить VK":
        try:
            link = vk_auth_link(user_id)
            send(
                user_id,
                "Нажми кнопку ниже и разреши доступ ВКонтакте. Пароль и токен мне присылать не нужно.",
                [[{"type": "link", "text": "Подключить VK", "url": link}],
                 [message_button("⬅️ В меню")]],
            )
        except Exception as exc:
            send(user_id, f"Не удалось начать подключение VK: {str(exc)[:300]}")
    elif text == "🔀 Создать связку":
        channels = my_channels(user_id)
        with db() as conn:
            groups = conn.execute(
                "SELECT * FROM vk_groups WHERE owner_user_id=%s", (user_id,)
            ).fetchall()
        if not channels:
            send(user_id, "Сначала добавь бота в канал MAX и нажми «Проверить каналы».",
                 [[message_button("➕ Добавить канал MAX")]])
        elif not groups:
            send(user_id, "Сначала подключи ВКонтакте.",
                 [[message_button("🔗 Подключить VK")]])
        else:
            set_flow(user_id, "choose_max", {})
            send(user_id, "Выбери исходный канал MAX:",
                 [[message_button(f"MAX-CHANNEL-{c['chat_id']} · {c['title']}")] for c in channels])
    elif text == "📋 Мои подключения":
        show_connections(user_id)
    elif text == "🕘 История публикаций":
        show_history(user_id)
    elif text == "❔ Помощь":
        send(
            user_id,
            "1. Добавь бота в свой канал MAX администратором с правом чтения публикаций.\n"
            "2. Подключи свой аккаунт VK через безопасную авторизацию.\n"
            "3. Создай связку MAX → VK.\n\n"
            "Можно подключить несколько каналов и сообществ.",
            [[message_button("➕ Добавить канал MAX"), message_button("🔗 Подключить VK")],
             [message_button("⬅️ В меню")]],
        )
    elif text.startswith("MAX-CHANNEL-"):
        match = re.match(r"MAX-CHANNEL-(-?\d+)", text)
        if not match:
            send(user_id, "Не удалось распознать канал. Попробуй ещё раз.")
            return
        chat_id = int(match.group(1))
        if not channel_admin_check(user_id, chat_id):
            send(user_id, "Твой аккаунт не найден среди администраторов этого канала.")
            return
        with db() as conn:
            channel = conn.execute(
                "SELECT * FROM max_channels WHERE chat_id=%s AND active=TRUE",
                (chat_id,),
            ).fetchone()
            if not channel:
                send(user_id, "MAX ещё не прислал событие добавления бота. Проверь, что бот добавлен администратором, затем нажми «Проверить каналы».")
                return
            conn.execute(
                """INSERT INTO user_channels(max_user_id,chat_id)
                   VALUES (%s,%s) ON CONFLICT DO NOTHING""",
                (user_id, chat_id),
            )
            state = conn.execute(
                "SELECT flow,flow_data FROM app_users WHERE max_user_id=%s",
                (user_id,),
            ).fetchone()
            conn.commit()
        flow = state.get("flow") if state else None
        flow_data = (state.get("flow_data") or {}) if state else {}
        if flow == "choose_max":
            set_flow(user_id, "choose_vk", {"max_chat_id": chat_id})
            with db() as conn:
                groups = conn.execute(
                    "SELECT * FROM vk_groups WHERE owner_user_id=%s ORDER BY name",
                    (user_id,),
                ).fetchall()
            send(user_id, "Теперь выбери сообщество VK:",
                 [[message_button(f"VK-GROUP-{g['group_id']} · {g['name']}")] for g in groups[:40]])
        elif flow == "choose_source" and flow_data.get("vk_group_id"):
            create_link(user_id, chat_id, int(flow_data["vk_group_id"]))
        else:
            send(user_id, f"Канал **{channel['title']}** подключён к твоему аккаунту.",
                 [[message_button("🔀 Создать связку"), message_button("📋 Мои подключения")],
                  [message_button("⬅️ В меню")]])
    elif text.startswith("VK-GROUP-"):
        match = re.match(r"VK-GROUP-(\d+)", text)
        if not match:
            send(user_id, "Не удалось распознать сообщество VK.")
            return
        group_id = int(match.group(1))
        state = get_user_flow(user_id) or {}
        flow_data = state.get("flow_data") or {}
        if state.get("flow") == "choose_vk" and flow_data.get("max_chat_id"):
            create_link(user_id, int(flow_data["max_chat_id"]), group_id)
        else:
            set_flow(user_id, "choose_source", {"vk_group_id": group_id})
            channels = my_channels(user_id)
            if channels:
                send(user_id, "Теперь выбери канал MAX:",
                     [[message_button(f"MAX-CHANNEL-{c['chat_id']} · {c['title']}")] for c in channels])
            else:
                send(user_id, "Сначала подключи канал MAX.",
                     [[message_button("➕ Добавить канал MAX")]])
    elif re.match(r"(ПАУЗА|ВКЛЮЧИТЬ) СВЯЗКА \d+", text):
        active = text.startswith("ВКЛЮЧИТЬ")
        connection_id = int(text.rsplit(" ", 1)[1])
        with db() as conn:
            conn.execute(
                "UPDATE connections SET active=%s WHERE id=%s AND owner_user_id=%s",
                (active, connection_id, user_id),
            )
            conn.commit()
        show_connections(user_id)
    elif re.match(r"УДАЛИТЬ СВЯЗКУ \d+", text):
        connection_id = int(text.rsplit(" ", 1)[1])
        with db() as conn:
            conn.execute(
                "DELETE FROM connections WHERE id=%s AND owner_user_id=%s",
                (connection_id, user_id),
            )
            conn.commit()
        show_connections(user_id)
    else:
        menu(user_id)


def publish_photo(token, group_id, photo_url):
    image = requests.get(photo_url, timeout=45)
    image.raise_for_status()
    content_type = image.headers.get("content-type", "image/jpeg").split(";", 1)[0]
    upload = vk_api_call("photos.getWallUploadServer", token, {"group_id": group_id})
    uploaded = requests.post(
        upload["upload_url"],
        files={"photo": ("max-image.jpg", image.content, content_type)},
        timeout=90,
    )
    uploaded.raise_for_status()
    data = uploaded.json()
    saved = vk_api_call("photos.saveWallPhoto", token, {
        "group_id": group_id,
        "photo": json.dumps(data.get("photo"), ensure_ascii=False),
        "server": data.get("server"),
        "hash": data.get("hash"),
    })
    photo = saved[0]
    return f"photo{photo['owner_id']}_{photo['id']}"


def publish_post(connection, message):
    body = message.get("body") or {}
    max_mid = str(body.get("mid") or "")
    if not max_mid:
        return
    with db() as conn:
        prior = conn.execute(
            "SELECT status FROM processed_posts WHERE connection_id=%s AND max_mid=%s FOR UPDATE",
            (connection["id"], max_mid),
        ).fetchone()
        if prior and prior["status"] == "posted":
            return
        if prior:
            conn.execute(
                """UPDATE processed_posts SET status='processing',attempts=attempts+1,
                   updated_at=now() WHERE connection_id=%s AND max_mid=%s""",
                (connection["id"], max_mid),
            )
        else:
            conn.execute(
                """INSERT INTO processed_posts(connection_id,max_mid,status,attempts)
                   VALUES (%s,%s,'processing',1)""",
                (connection["id"], max_mid),
            )
        conn.commit()

    token = vk_token_for_user(int(connection["owner_user_id"]))
    text = (body.get("text") or "").strip() or "Новая публикация в канале MAX."
    source_url = message.get("url") or ""
    vk_attachments = []
    notes = []
    for attachment in body.get("attachments") or []:
        kind = attachment.get("type")
        payload = attachment.get("payload") or {}
        if kind == "image" and payload.get("url"):
            try:
                vk_attachments.append(
                    publish_photo(token, int(connection["vk_group_id"]), payload["url"])
                )
            except Exception:
                notes.append("Фотографию не удалось перенести автоматически")
        elif kind == "video":
            notes.append("Видео можно открыть в оригинальной публикации MAX")
    if notes:
        text += "\n\n" + "\n".join(notes)
    if source_url:
        text += "\n\nОригинал в MAX: " + source_url
    guid = hashlib.sha256(
        f"maxvk:{connection['id']}:{max_mid}".encode()
    ).hexdigest()[:32]
    params = {
        "owner_id": -int(connection["vk_group_id"]),
        "from_group": 1,
        "message": text[:15000],
        "guid": guid,
    }
    if vk_attachments:
        params["attachments"] = ",".join(vk_attachments)
    result = vk_api_call("wall.post", token, params)
    with db() as conn:
        conn.execute(
            """UPDATE processed_posts SET vk_post_id=%s,status='posted',updated_at=now()
               WHERE connection_id=%s AND max_mid=%s""",
            (int(result["post_id"]), connection["id"], max_mid),
        )
        conn.commit()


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
                conn.execute(
                    """INSERT INTO max_channels(chat_id,title,is_channel,active)
                       VALUES (%s,%s,%s,TRUE)
                       ON CONFLICT(chat_id) DO UPDATE SET
                         title=EXCLUDED.title,is_channel=EXCLUDED.is_channel,active=TRUE""",
                    (int(chat_id), title, bool(update.get("is_channel", True))),
                )
                conn.commit()
        return

    if kind == "bot_removed":
        chat_id = update.get("chat_id")
        if chat_id is not None:
            with db() as conn:
                conn.execute(
                    "UPDATE max_channels SET active=FALSE WHERE chat_id=%s",
                    (int(chat_id),),
                )
                conn.execute(
                    "UPDATE connections SET active=FALSE WHERE max_chat_id=%s",
                    (int(chat_id),),
                )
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
                rows = conn.execute(
                    """SELECT id,owner_user_id,vk_group_id FROM connections
                       WHERE max_chat_id=%s AND active=TRUE""",
                    (int(chat_id),),
                ).fetchall()
            for row in rows:
                publish_post(row, message)
            return
        sender = message.get("sender") or update.get("user") or {}
        user_id = sender.get("user_id") or sender.get("id")
        text = (message.get("body") or {}).get("text") or ""
        if user_id:
            handle_dm(int(user_id), text)


def process_one_event():
    with db() as conn:
        job = conn.execute(
            """SELECT * FROM webhook_events
               WHERE (status IN ('new','retry') AND available_at<=now())
                  OR (status='processing' AND processing_started_at < now() - interval '5 minutes')
               ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"""
        ).fetchone()
        if not job:
            return False
        conn.execute(
            """UPDATE webhook_events SET status='processing',attempts=attempts+1,
               processing_started_at=now() WHERE id=%s""",
            (job["id"],),
        )
        conn.commit()
    try:
        process_update(job["payload"])
        with db() as conn:
            conn.execute(
                """UPDATE webhook_events SET status='done',last_error=NULL,
                   processing_started_at=NULL WHERE id=%s""",
                (job["id"],),
            )
            conn.commit()
    except Exception as exc:
        logger.exception("Webhook event %s failed; retry will be scheduled", job["id"])
        attempts = int(job["attempts"]) + 1
        status = "failed" if attempts >= 10 else "retry"
        delay = min(3600, 15 * (2 ** min(attempts, 8)))
        with db() as conn:
            conn.execute(
                """UPDATE webhook_events SET status=%s,last_error=%s,
                   processing_started_at=NULL,
                   available_at=now()+(%s || ' seconds')::interval WHERE id=%s""",
                (status, str(exc)[:800], delay, job["id"]),
            )
            conn.commit()
    return True


def worker_loop():
    while True:
        try:
            if not process_one_event():
                time.sleep(1)
        except Exception:
            logger.exception("Background worker loop failed")
            time.sleep(3)


def register_webhook():
    if not (MAX_WEBHOOK_URL and MAX_WEBHOOK_SECRET and MAX_BOT_TOKEN):
        return
    if not MAX_WEBHOOK_URL.startswith("https://"):
        raise RuntimeError("MAX_WEBHOOK_URL must use HTTPS.")
    max_call("POST", "/subscriptions", body={
        "url": MAX_WEBHOOK_URL,
        "update_types": [
            "bot_added", "bot_removed", "bot_started", "message_created",
            "message_edited", "bot_admin_permissions_changed",
        ],
        "secret": MAX_WEBHOOK_SECRET,
    })


def seed_existing_channels():
    for value in [item.strip() for item in INITIAL_MAX_CHANNEL_IDS.split(",") if item.strip()]:
        try:
            chat_id = int(value)
            info = max_call("GET", f"/chats/{chat_id}")
            with db() as conn:
                conn.execute(
                    """INSERT INTO max_channels(chat_id,title,is_channel,active)
                       VALUES (%s,%s,TRUE,TRUE)
                       ON CONFLICT(chat_id) DO UPDATE SET title=EXCLUDED.title,active=TRUE""",
                    (chat_id, info.get("title") or f"Канал {chat_id}"),
                )
                conn.commit()
        except Exception:
            # The user can also add the bot again to generate bot_added.
            continue


@app.on_event("startup")
def startup():
    global worker_started
    init_db()
    seed_existing_channels()
    register_webhook()
    with worker_lock:
        if not worker_started:
            threading.Thread(
                target=worker_loop, daemon=True, name="max-vk-worker"
            ).start()
            worker_started = True


@app.get("/")
def home():
    return {"service": APP_NAME, "status": "running", "health": "/health"}


@app.get("/health")
def health():
    return {"ok": True, "service": APP_NAME, "version": "0.2.0"}


@app.post("/max/webhook")
async def max_webhook(request: Request):
    if not MAX_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")
    supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
    if not secrets.compare_digest(supplied, MAX_WEBHOOK_SECRET):
        raise HTTPException(status_code=401, detail="Invalid webhook secret.")
    payload = await request.json()
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    with db() as conn:
        conn.execute(
            """INSERT INTO webhook_events(fingerprint,payload)
               VALUES (%s,%s::jsonb) ON CONFLICT(fingerprint) DO NOTHING""",
            (fingerprint, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
    return JSONResponse({"ok": True})


@app.get("/vk/callback")
def vk_callback(
    code: str | None = None,
    state: str | None = None,
    device_id: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
):
    if error:
        return HTMLResponse(
            "<h2>Авторизация VK отменена</h2>"
            "<p>Вернись в MAX и повтори подключение, если нужно.</p>"
        )
    try:
        complete_vk_oauth(code or "", state or "", device_id or "")
    except Exception as exc:
        # Never include tokens, verifier, or authorization codes in the response.
        return HTMLResponse(
            "<h2>Не удалось подключить VK</h2>"
            f"<p>{str(exc)[:300]}</p>"
            "<p>Вернись в MAX и попробуй подключить аккаунт ещё раз.</p>",
            status_code=400,
        )
    return HTMLResponse(
        "<h2>ВКонтакте подключён ✅</h2>"
        "<p>Вернись в MAX: бот отправил список доступных сообществ.</p>"
    )
