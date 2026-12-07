import os
import requests

TOKEN = os.environ.get("MAX_BOT_TOKEN")
ROOT_CA = os.environ.get("MAX_ROOT_CA_PATH")
CHANNEL_ID = os.environ.get("MAX_CHANNEL_ID")
BASE_URL = "https://platform-api2.max.ru"

if not TOKEN:
    raise SystemExit("MAX_BOT_TOKEN is not configured in GitHub Secrets.")
if not ROOT_CA or not os.path.isfile(ROOT_CA):
    raise SystemExit("MAX_ROOT_CA_PATH is missing or the trusted CA file was not found.")
if not CHANNEL_ID:
    raise SystemExit("MAX_CHANNEL_ID is not configured.")

session = requests.Session()
session.headers.update({
    "Authorization": TOKEN,
    "Accept": "application/json",
})

def get_json(path, params=None):
    response = session.get(
        f"{BASE_URL}{path}",
        params=params,
        timeout=30,
        verify=ROOT_CA,
    )
    print(f"{path}: HTTP {response.status_code}")
    if not response.ok:
        print("MAX API response:", response.text[:1000])
    response.raise_for_status()
    return response.json()

def main():
    print("Checking MAX bot authorization...")
    bot = get_json("/me")
    bot_id = bot.get("user_id")
    print("Bot authorization: OK")
    print("Bot username:", bot.get("username", "(not returned)"))
    print("Bot ID:", bot_id)

    print("Checking bot administrator permissions in the source channel...")
    admin_data = get_json(f"/chats/{CHANNEL_ID}/members/admins")
    members = admin_data.get("members", [])
    bot_admin = next(
        (member for member in members if str(member.get("user_id")) == str(bot_id)),
        None,
    )

    if bot_admin is None:
        print("The bot was not found in the channel administrator list.")
    else:
        permissions = bot_admin.get("permissions") or []
        print("Bot is administrator:", bot_admin.get("is_admin"))
        print("Current bot permissions:", permissions)
        print("Can read all channel posts:", "read_all_messages" in permissions)
        print("Can publish to channel:", "write" in permissions)

    print("Checking available MAX updates...")
    data = get_json("/updates", params={"limit": 100, "timeout": 0})
    updates = data.get("updates", [])
    print("Updates returned:", len(updates))

    for item in updates:
        message = item.get("message") or {}
        recipient = message.get("recipient") or {}
        body = message.get("body") or {}
        print({
            "update_type": item.get("update_type"),
            "chat_id": item.get("chat_id") or recipient.get("chat_id"),
            "is_channel": item.get("is_channel"),
            "timestamp": item.get("timestamp"),
            "has_text": bool(body.get("text")),
            "attachments_count": len(body.get("attachments") or []),
        })

    print("Marker present:", data.get("marker") is not None)
    print("MAX API diagnostic completed. No VK posts were created.")

if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.SSLError as exc:
        print("TLS certificate verification failed. Check the trusted root certificate setup.")
        raise SystemExit(2) from exc
    except requests.exceptions.HTTPError as exc:
        print("MAX API returned an HTTP error:", str(exc))
        raise SystemExit(3) from exc
    except requests.exceptions.RequestException as exc:
        print("MAX API connection failed:", str(exc))
        raise SystemExit(4) from exc
