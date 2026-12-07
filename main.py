import os
import sys
import requests

TOKEN = os.environ.get("MAX_BOT_TOKEN")
ROOT_CA = os.environ.get("MAX_ROOT_CA_PATH")
BASE_URL = "https://platform-api2.max.ru"

if not TOKEN:
    raise SystemExit("MAX_BOT_TOKEN is not configured in GitHub Secrets.")

if not ROOT_CA or not os.path.isfile(ROOT_CA):
    raise SystemExit("MAX_ROOT_CA_PATH is missing or the trusted CA file was not found.")

session = requests.Session()
session.headers.update({
    "Authorization": TOKEN,
    "Accept": "application/json",
})

def get_json(path, params=None):
    url = f"{BASE_URL}{path}"
    response = session.get(
        url,
        params=params,
        timeout=30,
        verify=ROOT_CA,
    )
    print(f"{path}: HTTP {response.status_code}")
    if not response.ok:
        # Keep server diagnostics, but never print request headers or secrets.
        print("MAX API response:", response.text[:1000])
    response.raise_for_status()
    return response.json()

def main():
    print("Checking MAX bot authorization...")
    bot = get_json("/me")
    print("Bot authorization: OK")
    print("Bot username:", bot.get("username", "(not returned)"))
    print("Bot ID:", bot.get("user_id", "(not returned)"))

    print("Checking available MAX updates...")
    data = get_json("/updates", params={"limit": 100, "timeout": 0})
    updates = data.get("updates", [])
    print("Updates returned:", len(updates))

    for item in updates:
        print({
            "update_type": item.get("update_type"),
            "chat_id": item.get("chat_id"),
            "is_channel": item.get("is_channel"),
            "timestamp": item.get("timestamp"),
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
