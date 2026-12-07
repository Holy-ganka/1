import os
import requests

MAX_TOKEN = os.environ.get("MAX_BOT_TOKEN")
MAX_ROOT_CA = os.environ.get("MAX_ROOT_CA_PATH")
MAX_CHANNEL_ID = os.environ.get("MAX_CHANNEL_ID")
VK_TOKEN = os.environ.get("VK_ACCESS_TOKEN")
VK_GROUP_ID = "211303526"
VK_API_VERSION = "5.199"

def max_get(path, params=None):
    response = requests.get(
        f"https://platform-api2.max.ru{path}",
        headers={"Authorization": MAX_TOKEN, "Accept": "application/json"},
        params=params,
        timeout=30,
        verify=MAX_ROOT_CA,
    )
    response.raise_for_status()
    return response.json()

def vk_raw_call(method, params=None):
    payload = dict(params or {})
    payload["v"] = VK_API_VERSION
    response = requests.post(
        f"https://api.vk.ru/method/{method}",
        headers={"Authorization": f"Bearer {VK_TOKEN}"},
        data=payload,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()

def main():
    for key, value in {
        "MAX_BOT_TOKEN": MAX_TOKEN,
        "MAX_ROOT_CA_PATH": MAX_ROOT_CA,
        "MAX_CHANNEL_ID": MAX_CHANNEL_ID,
        "VK_ACCESS_TOKEN": VK_TOKEN,
    }.items():
        if not value:
            raise SystemExit(f"{key} is not configured.")
    if not os.path.isfile(MAX_ROOT_CA):
        raise SystemExit("The verified MAX root CA file is missing.")

    print("=== MAX source history check ===")
    history = max_get("/messages", {"chat_id": MAX_CHANNEL_ID, "count": 5})
    messages = history.get("messages", [])
    print("Recent MAX posts returned:", len(messages))
    for msg in messages:
        body = msg.get("body") or {}
        attachments = body.get("attachments") or []
        recipient = msg.get("recipient") or {}
        print({
            "mid": body.get("mid"),
            "timestamp": msg.get("timestamp"),
            "channel_id": recipient.get("chat_id"),
            "text_length": len(body.get("text") or ""),
            "attachment_types": [a.get("type") for a in attachments],
            "attachment_count": len(attachments),
            "has_public_link": bool(msg.get("url")),
        })

    print("=== Safe VK wall.post permission probe ===")
    probe = vk_raw_call("wall.post", {
        # Deliberately invalid owner_id: VK must reject this request
        # before creating any post on the real community wall.
        "owner_id": "INVALID_OWNER_ID_FOR_PERMISSION_CHECK",
        "from_group": 1,
        "message": "This request must never be published.",
    })
    error = probe.get("error")
    if not error:
        raise RuntimeError("Unexpected VK response without an error; no post was intentionally sent.")
    code = error.get("error_code")
    message = error.get("error_msg", "")
    print("VK wall.post validation response code:", code)
    print("VK wall.post validation response:", message)
    if code == 27:
        raise RuntimeError("VK rejected wall.post with this community token (error 27).")
    if code == 100:
        print("VK accepted the wall.post method and rejected only the intentionally invalid owner_id.")
        print("This confirms method-level access without publishing anything.")
    else:
        raise RuntimeError(f"VK returned unexpected validation code {code}: {message}")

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
