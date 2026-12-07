import os
import sys
import requests
import certifi

TOKEN = os.environ.get("MAX_BOT_TOKEN")
BASE_URL = "https://platform-api.max.ru"

if not TOKEN:
    raise SystemExit("MAX_BOT_TOKEN is not configured in GitHub Secrets.")

session = requests.Session()
session.headers.update({
    "Authorization": TOKEN,
    "Accept": "application/json",
})

def main():
    url = f"{BASE_URL}/updates"
    try:
        response = session.get(
            url,
            params={"limit": 100, "timeout": 0},
            timeout=30,
            verify=certifi.where(),
        )
        print("HTTP status:", response.status_code)
        print("Response content type:", response.headers.get("content-type", "unknown"))
        print("Response preview:", response.text[:1500])
        response.raise_for_status()
    except requests.exceptions.SSLError as exc:
        print("TLS verification failed for the MAX API host.")
        print("This is a certificate/endpoint issue, not proof that the bot token is wrong.")
        raise SystemExit(2) from exc
    except requests.exceptions.RequestException as exc:
        print("MAX API request failed:", str(exc))
        raise SystemExit(3) from exc

    try:
        data = response.json()
    except ValueError as exc:
        print("MAX API response was not valid JSON.")
        raise SystemExit(4) from exc

    updates = data.get("updates", [])
    print("Updates returned:", len(updates))
    for item in updates:
        print({
            "update_type": item.get("update_type"),
            "chat_id": item.get("chat_id"),
            "message_id": item.get("message", {}).get("body", {}).get("mid")
                if isinstance(item.get("message"), dict) else None,
        })
    print("Marker present:", bool(data.get("marker")))

if __name__ == "__main__":
    main()
