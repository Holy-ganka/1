import os
import requests

MAX_TOKEN = os.environ.get("MAX_BOT_TOKEN")
MAX_ROOT_CA = os.environ.get("MAX_ROOT_CA_PATH")
MAX_CHANNEL_ID = os.environ.get("MAX_CHANNEL_ID")
VK_TOKEN = os.environ.get("VK_ACCESS_TOKEN")
VK_API_VERSION = "5.199"

if not MAX_TOKEN:
    raise SystemExit("MAX_BOT_TOKEN is not configured.")
if not MAX_ROOT_CA or not os.path.isfile(MAX_ROOT_CA):
    raise SystemExit("The verified MAX root CA file is missing.")
if not MAX_CHANNEL_ID:
    raise SystemExit("MAX_CHANNEL_ID is not configured.")
if not VK_TOKEN:
    raise SystemExit("VK_ACCESS_TOKEN is not configured.")

def max_get(path, params=None):
    response = requests.get(
        f"https://platform-api2.max.ru{path}",
        headers={"Authorization": MAX_TOKEN, "Accept": "application/json"},
        params=params,
        timeout=30,
        verify=MAX_ROOT_CA,
    )
    print(f"MAX {path}: HTTP {response.status_code}")
    if not response.ok:
        print("MAX response:", response.text[:1000])
    response.raise_for_status()
    return response.json()

def vk_call(method, params=None):
    payload = dict(params or {})
    payload["v"] = VK_API_VERSION
    response = requests.get(
        f"https://api.vk.ru/method/{method}",
        headers={"Authorization": f"Bearer {VK_TOKEN}"},
        params=payload,
        timeout=30,
    )
    print(f"VK {method}: HTTP {response.status_code}")
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        error = data["error"]
        # Never print the access token or request URL.
        raise RuntimeError(
            f"VK API error {error.get('error_code')}: {error.get('error_msg')}"
        )
    return data.get("response")

def main():
    print("=== MAX diagnostic ===")
    bot = max_get("/me")
    bot_id = bot.get("user_id")
    print("MAX bot authorization: OK")
    print("MAX bot username:", bot.get("username", "(not returned)"))
    print("MAX bot ID:", bot_id)

    admins = max_get(f"/chats/{MAX_CHANNEL_ID}/members/admins")
    bot_admin = next(
        (member for member in admins.get("members", [])
         if str(member.get("user_id")) == str(bot_id)),
        None,
    )
    if not bot_admin:
        print("MAX bot administrator record was not found.")
    else:
        permissions = bot_admin.get("permissions") or []
        print("MAX channel permissions:", permissions)
        print("MAX can read all messages:", "read_all_messages" in permissions)
        print("MAX can write:", "write" in permissions)

    updates = max_get("/updates", {"limit": 100, "timeout": 0})
    print("MAX updates currently available:", len(updates.get("updates", [])))
    print("MAX marker present:", updates.get("marker") is not None)

    print("=== VK diagnostic ===")
    resolved = vk_call("utils.resolveScreenName", {"screen_name": "moholife"})
    print("VK screen name resolution:", resolved)
    if not resolved or resolved.get("type") != "group":
        raise RuntimeError("The VK short name did not resolve to a community.")
    print("VK community ID:", resolved.get("object_id"))
    print("VK key accepted for community lookup: OK")
    print("Diagnostic completed. No VK posts were created.")

if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.SSLError as exc:
        print("TLS certificate verification failed.")
        raise SystemExit(2) from exc
    except requests.exceptions.HTTPError as exc:
        print("HTTP request failed:", str(exc))
        raise SystemExit(3) from exc
    except (requests.exceptions.RequestException, RuntimeError) as exc:
        print("Diagnostic failed:", str(exc))
        raise SystemExit(4) from exc
