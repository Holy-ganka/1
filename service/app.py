import os
import re
import json
import time
import logging
import secrets
import hashlib
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from html import escape

import psycopg
import requests
from psycopg.rows import dict_row
from cryptography.fernet import Fernet
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

APP_NAME = "Автопостинг MAX → VK"
MAX_API = "https://platform-api2.max.ru"
VK_API = "https://api.vk.ru/method"
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.199")

DATABASE_URL = os.getenv("DATABASE_URL", "")
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
MAX_WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "") or (PUBLIC_BASE_URL + "/max/webhook" if PUBLIC_BASE_URL else "")
MAX_ROOT_CA_PATH = os.getenv("MAX_ROOT_CA_PATH", "/app/certs/russian_trusted_root_ca.pem")
INITIAL_MAX_CHANNEL_IDS = os.getenv("INITIAL_MAX_CHANNEL_IDS", "")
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
            token_enc TEXT,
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
            last_error TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(connection_id, max_mid))""",
        """CREATE TABLE IF NOT EXISTS vk_setup_forms (
            key_hash TEXT PRIMARY KEY,
            max_user_id BIGINT NOT NULL REFERENCES app_users(max_user_id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ NOT NULL)""",
    ]
    with db() as conn:
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "ALTER TABLE webhook_events ADD COLUMN IF NOT EXISTS processing_started_at TIMESTAMPTZ"
        )
        conn.execute(
            "ALTER TABLE vk_groups ADD COLUMN IF NOT EXISTS token_enc TEXT"
        )
        conn.execute(
            "ALTER TABLE processed_posts ADD COLUMN IF NOT EXISTS last_error TEXT"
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


def vk_token_for_group(user_id, group_id):
    with db() as conn:
        row = conn.execute(
            """SELECT token_enc FROM vk_groups
               WHERE owner_user_id=%s AND group_id=%s""",
            (user_id, group_id),
        ).fetchone()
    if not row or not row.get("token_enc"):
        raise RuntimeError("Для этого сообщества не сохранён ключ доступа VK. Подключи его заново.")
    return decrypt(row["token_enc"])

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
        [message_button("➕ Добавить канал MAX")],
        [message_button("🔗 Подключить VK")],
        [message_button("🔀 Создать связку")],
        [message_button("📋 Мои подключения")],
        [message_button("🕘 История публикаций")],
        [message_button("❔ Помощь")],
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


def bot_can_read_channel(chat_id):
    member = max_call("GET", f"/chats/{chat_id}/members/me")
    permissions = set(member.get("permissions") or [])
    return "read_all_messages" in permissions


def my_channels(user_id):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM max_channels WHERE active=TRUE AND is_channel=TRUE ORDER BY added_at DESC"
        ).fetchall()
    result = []
    for row in rows:
        try:
            if channel_admin_check(user_id, int(row["chat_id"])) and bot_can_read_channel(int(row["chat_id"])):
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


def vk_setup_link(user_id):
    if not PUBLIC_BASE_URL.startswith("https://"):
        raise RuntimeError("Для безопасного подключения VK сначала нужен публичный HTTPS-адрес сервиса.")
    one_time_key = secrets.token_urlsafe(32)
    key_hash = hashlib.sha256(one_time_key.encode()).hexdigest()
    with db() as conn:
        conn.execute("DELETE FROM vk_setup_forms WHERE expires_at<=now()")
        conn.execute(
            """INSERT INTO vk_setup_forms(key_hash,max_user_id,expires_at)
               VALUES (%s,%s,%s)""",
            (key_hash, user_id, datetime.now(timezone.utc) + timedelta(minutes=15)),
        )
        conn.commit()
    return PUBLIC_BASE_URL + "/connect/vk?key=" + one_time_key


def resolve_vk_community(token, community_url):
    value = (community_url or "").strip()
    if not value:
        raise RuntimeError("Укажи ссылку на сообщество VK.")

    if re.fullmatch(r"\d+", value):
        group_id = int(value)
    else:
        candidate = value if "://" in value else "https://" + value
        parsed = urlparse(candidate)
        host = (parsed.netloc or "").lower()
        if host not in {"vk.ru", "www.vk.ru", "m.vk.ru", "vk.com", "www.vk.com", "m.vk.com"}:
            raise RuntimeError("Укажи ссылку вида https://vk.ru/shortname или числовой ID.")
        screen_name = parsed.path.strip("/").split("/", 1)[0].split("?", 1)[0]
        if not screen_name:
            raise RuntimeError("Не удалось прочитать короткое имя сообщества из ссылки.")
        id_match = re.fullmatch(r"(?:club|public)?(\d+)", screen_name)
        if id_match:
            group_id = int(id_match.group(1))
        else:
            resolved = vk_api_call(
                "utils.resolveScreenName", token, {"screen_name": screen_name}
            )
            if not resolved or resolved.get("type") != "group":
                raise RuntimeError("Ссылка не распознаётся как сообщество VK.")
            group_id = int(resolved["object_id"])

    permissions = vk_api_call("groups.getTokenPermissions", token)
    allowed = {
        item.get("name")
        for item in (permissions or {}).get("permissions", [])
        if item.get("name")
    }
    if "wall" not in allowed:
        raise RuntimeError(
            "В ключе VK нет разрешения «Стена». Создай новый ключ сообщества с этим разрешением."
        )

    details = vk_api_call("groups.getById", token, {"group_id": group_id})
    groups = (details or {}).get("groups", [])
    matching = next(
        (item for item in groups if int(item.get("id", 0)) == group_id),
        None,
    )
    if not matching:
        raise RuntimeError(
            "Этот ключ не принадлежит указанному сообществу. "
            "Проверь, что ссылка и ключ взяты из одного и того же сообщества."
        )

    # No publication is performed during setup. The first real test post is
    # a separate, explicit end-to-end check after the service is deployed.
    return group_id, matching.get("name") or f"Сообщество {group_id}", matching.get("screen_name")

def save_vk_community(user_id, one_time_key, community_url, community_token):
    if not one_time_key or not community_token:
        raise RuntimeError("Заполни оба поля формы.")
    if len(community_token) > 4096 or len(community_token) < 20:
        raise RuntimeError("Ключ VK выглядит некорректным. Скопируй его полностью.")
    key_hash = hashlib.sha256(one_time_key.encode()).hexdigest()
    with db() as conn:
        form = conn.execute(
            """SELECT * FROM vk_setup_forms
               WHERE key_hash=%s AND max_user_id=%s AND expires_at>now()""",
            (key_hash, user_id),
        ).fetchone()
        if not form:
            raise RuntimeError("Ссылка подключения истекла или уже использована. Вернись в MAX и нажми «Подключить VK» ещё раз.")

    group_id, label, screen_name = resolve_vk_community(community_token, community_url)
    with db() as conn:
        conn.execute(
            """INSERT INTO vk_groups(owner_user_id,group_id,name,screen_name,token_enc)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT(owner_user_id,group_id)
               DO UPDATE SET name=EXCLUDED.name,screen_name=EXCLUDED.screen_name,
                             token_enc=EXCLUDED.token_enc""",
            (user_id, group_id, label, screen_name, encrypt(community_token)),
        )
        conn.execute("DELETE FROM vk_setup_forms WHERE key_hash=%s", (key_hash,))
        conn.commit()
    return group_id, label


def vk_setup_form_html(one_time_key, error=None):
    safe_key = escape(one_time_key, quote=True)
    error_html = f'<p class="error">{escape(str(error))}</p>' if error else ""
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Подключение сообщества VK</title>
<style>
body{{font-family:Arial,sans-serif;background:#f4f6fb;margin:0;padding:24px;color:#17233c}}
.card{{max-width:480px;margin:6vh auto;background:white;border-radius:18px;padding:26px;box-shadow:0 12px 40px #17233c18}}
h1{{font-size:23px;margin-top:0}}p{{line-height:1.5;color:#46536a}}
label{{display:block;font-weight:600;margin:18px 0 7px}}
input{{box-sizing:border-box;width:100%;padding:13px;border:1px solid #cbd3df;border-radius:10px;font-size:16px}}
button{{width:100%;margin-top:22px;border:0;border-radius:10px;background:#2787ed;color:white;padding:14px;font-size:16px;font-weight:700}}
.error{{background:#fff1f0;color:#a12118;padding:12px;border-radius:9px}}
.note{{font-size:13px;color:#65728a}}
</style></head>
<body><main class="card">
<h1>Подключить сообщество VK</h1>
<p>В настройках сообщества VK открой «Работа с API» → «Ключи доступа» и создай ключ с правом публикации на стене. Вставь сюда ссылку на сообщество и ключ.</p>
{error_html}
<form method="post" action="/connect/vk">
<input type="hidden" name="key" value="{safe_key}">
<label for="community_url">Ссылка на сообщество VK или его ID</label>
<input id="community_url" name="community_url" placeholder="https://vk.ru/moholife" required>
<label for="community_token">Ключ доступа сообщества</label>
<input id="community_token" name="community_token" type="password" autocomplete="off" spellcheck="false" required>
<p class="note">Ключ передаётся по HTTPS и хранится в зашифрованном виде. Не отправляй его в общий чат MAX.</p>
<button type="submit">Подключить сообщество</button>
</form></main></body></html>"""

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
        "Текст новых публикаций и ссылка на оригинал будут отправляться автоматически. "
        "Фото и видео пока остаются в MAX.",
        [[message_button("🔀 Создать связку")],
         [message_button("📋 Мои подключения")],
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
            """SELECT p.max_mid,p.vk_post_id,p.status,p.last_error,p.updated_at,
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
        if row.get("status") == "failed":
            lines.append("  Проверь ключ VK и разрешения сообщества.")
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
            link = vk_setup_link(user_id)
            send(
                user_id,
                "Открой защищённую форму, чтобы подключить сообщество VK. "
                "Ключ будет зашифрован и не попадёт в историю переписки бота.",
                [[{"type": "link", "text": "Открыть форму подключения VK", "url": link}],
                 [message_button("⬅️ В меню")]],
            )
        except Exception as exc:
            send(user_id, f"Не удалось создать форму подключения: {str(exc)[:300]}")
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
            "2. Подключи сообщество VK через защищённую форму: понадобится ключ доступа сообщества с разрешением «Стена».\n"
            "3. Создай связку MAX → VK.\n\n"
            "Можно подключить несколько каналов и сообществ.",
            [[message_button("➕ Добавить канал MAX")],
             [message_button("🔗 Подключить VK")],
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
        if not bot_can_read_channel(chat_id):
            send(
                user_id,
                "Я есть в канале, но у меня нет права читать все публикации. "
                "Открой настройки администраторов MAX и включи для бота право read_all_messages.",
            )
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
                   last_error=NULL,updated_at=now()
                   WHERE connection_id=%s AND max_mid=%s""",
                (connection["id"], max_mid),
            )
        else:
            conn.execute(
                """INSERT INTO processed_posts(connection_id,max_mid,status,attempts)
                   VALUES (%s,%s,'processing',1)""",
                (connection["id"], max_mid),
            )
        conn.commit()

    try:
        token = vk_token_for_group(
            int(connection["owner_user_id"]), int(connection["vk_group_id"])
        )
        text = (body.get("text") or "").strip() or "Новая публикация в канале MAX."
        source_url = message.get("url") or ""
        attachment_types = {
            str(item.get("type")) for item in (body.get("attachments") or [])
            if item.get("type")
        }
        notes = []
        if "image" in attachment_types:
            notes.append("В MAX-посте есть фотография; она доступна по ссылке на оригинал.")
        if "video" in attachment_types:
            notes.append("В MAX-посте есть видео; оно доступно по ссылке на оригинал.")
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
        result = vk_api_call("wall.post", token, params)
        with db() as conn:
            conn.execute(
                """UPDATE processed_posts SET vk_post_id=%s,status='posted',
                   last_error=NULL,updated_at=now()
                   WHERE connection_id=%s AND max_mid=%s""",
                (int(result["post_id"]), connection["id"], max_mid),
            )
            conn.commit()
    except Exception as exc:
        try:
            with db() as conn:
                conn.execute(
                    """UPDATE processed_posts SET status='failed',last_error=%s,
                       updated_at=now() WHERE connection_id=%s AND max_mid=%s""",
                    (str(exc)[:1000], connection["id"], max_mid),
                )
                conn.commit()
        except Exception:
            logger.exception("Could not save post failure for MAX mid %s", max_mid)
        raise


def handle_dm_safely(user_id, text):
    try:
        handle_dm(user_id, text)
    except Exception:
        logger.exception("Could not handle private MAX command for user %s", user_id)
        try:
            send(
                user_id,
                "Не удалось выполнить это действие. Проверь, что бот добавлен в канал "
                "администратором и у него есть право читать публикации, а ключ VK активен. "
                "Попробуй ещё раз или открой «Помощь».",
                [[message_button("❔ Помощь")], [message_button("⬅️ В меню")]],
            )
        except Exception:
            logger.exception("Could not send command failure notice to MAX user %s", user_id)


def classify_message(message):
    recipient = message.get("recipient") or {}
    chat_type = recipient.get("chat_type")
    if chat_type == "channel":
        chat_id = recipient.get("chat_id")
        return ("channel", int(chat_id)) if chat_id is not None else ("ignore", None)
    if chat_type == "dialog":
        sender = message.get("sender") or {}
        user_id = sender.get("user_id") or sender.get("id")
        return ("dialog", int(user_id)) if user_id is not None else ("ignore", None)
    return ("ignore", None)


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
        route, target_id = classify_message(message)
        if route == "channel":
            with db() as conn:
                rows = conn.execute(
                    """SELECT id,owner_user_id,vk_group_id FROM connections
                       WHERE max_chat_id=%s AND active=TRUE""",
                    (target_id,),
                ).fetchall()
            for row in rows:
                publish_post(row, message)
            return

        if route == "dialog":
            text = (message.get("body") or {}).get("text") or ""
            handle_dm_safely(target_id, text)
            return

        # Do not publish messages from ordinary group chats.
        return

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

    expected_types = [
        "bot_added", "bot_removed", "bot_started", "message_created",
    ]
    secret_hash = hashlib.sha256(MAX_WEBHOOK_SECRET.encode()).hexdigest()

    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"""
        )
        stored = conn.execute(
            "SELECT value FROM app_settings WHERE key='max_webhook_secret_hash'"
        ).fetchone()
        conn.commit()

    current = max_call("GET", "/subscriptions").get("subscriptions", [])
    same_url = next(
        (item for item in current if item.get("url") == MAX_WEBHOOK_URL),
        None,
    )
    current_types = set((same_url or {}).get("update_types") or [])
    secret_unchanged = bool(stored and stored.get("value") == secret_hash)

    if same_url and set(expected_types).issubset(current_types) and secret_unchanged:
        return

    if same_url:
        max_call("DELETE", "/subscriptions", params={"url": MAX_WEBHOOK_URL})

    result = max_call("POST", "/subscriptions", body={
        "url": MAX_WEBHOOK_URL,
        "update_types": expected_types,
        "secret": MAX_WEBHOOK_SECRET,
    })
    if isinstance(result, dict) and result.get("success") is False:
        raise RuntimeError(result.get("message") or "MAX webhook registration failed.")

    with db() as conn:
        conn.execute(
            """INSERT INTO app_settings(key,value,updated_at)
               VALUES ('max_webhook_secret_hash',%s,now())
               ON CONFLICT(key) DO UPDATE SET
                 value=EXCLUDED.value,updated_at=now()""",
            (secret_hash,),
        )
        conn.commit()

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
    required = {
        "MAX_BOT_TOKEN": MAX_BOT_TOKEN,
        "MAX_WEBHOOK_SECRET": MAX_WEBHOOK_SECRET,
        "PUBLIC_BASE_URL": PUBLIC_BASE_URL,
        "FERNET_KEY": FERNET_KEY,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError("Missing required settings: " + ", ".join(missing))
    if not PUBLIC_BASE_URL.startswith("https://"):
        raise RuntimeError("PUBLIC_BASE_URL must use HTTPS.")
    if not re.fullmatch(r"[A-Za-z0-9-]{5,256}", MAX_WEBHOOK_SECRET):
        raise RuntimeError("MAX_WEBHOOK_SECRET must be 5–256 letters, digits or hyphens.")
    if not MAX_WEBHOOK_URL.startswith("https://"):
        raise RuntimeError("MAX_WEBHOOK_URL must use HTTPS.")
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


@app.get("/connect/vk", response_class=HTMLResponse)
def connect_vk_form(key: str = ""):
    if not key:
        return HTMLResponse("<h2>Ссылка подключения не указана</h2>", status_code=400)
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    with db() as conn:
        form = conn.execute(
            "SELECT 1 FROM vk_setup_forms WHERE key_hash=%s AND expires_at>now()",
            (key_hash,),
        ).fetchone()
    if not form:
        return HTMLResponse("<h2>Ссылка подключения истекла</h2><p>Вернись в MAX и нажми «Подключить VK» ещё раз.</p>", status_code=410)
    return HTMLResponse(vk_setup_form_html(key))


@app.post("/connect/vk", response_class=HTMLResponse)
async def connect_vk_submit(request: Request):
    body = (await request.body()).decode("utf-8", errors="replace")
    fields = parse_qs(body, keep_blank_values=True)
    key = (fields.get("key") or [""])[0]
    community_url = (fields.get("community_url") or [""])[0]
    community_token = (fields.get("community_token") or [""])[0].strip()
    key_hash = hashlib.sha256(key.encode()).hexdigest() if key else ""
    with db() as conn:
        form = conn.execute(
            """SELECT max_user_id FROM vk_setup_forms
               WHERE key_hash=%s AND expires_at>now()""",
            (key_hash,),
        ).fetchone()
    if not form:
        return HTMLResponse(
            "<h2>Ссылка подключения истекла</h2><p>Вернись в MAX и создай новую форму.</p>",
            status_code=410,
        )
    user_id = int(form["max_user_id"])
    try:
        group_id, name = save_vk_community(
            user_id, key, community_url, community_token
        )
    except Exception as exc:
        # Never echo the submitted token, form body, or authorization header.
        safe_message = str(exc).replace(community_token, "[скрыто]")[:300]
        return HTMLResponse(
            vk_setup_form_html(key, safe_message),
            status_code=400,
        )
    try:
        send(user_id, f"✅ Сообщество **{name}** подключено (ID {group_id}). Теперь создай связку MAX → VK.",
             [[message_button("🔀 Создать связку"), message_button("📋 Мои подключения")],
              [message_button("⬅️ В меню")]])
    except Exception:
        pass
    return HTMLResponse(
        "<h2>Сообщество VK подключено ✅</h2>"
        "<p>Ключ сохранён в зашифрованном виде. Вернись в MAX и нажми «Создать связку».</p>"
    )
