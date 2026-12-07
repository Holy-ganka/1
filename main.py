import os
import json
import base64
import hashlib
import time
import requests

MAX_TOKEN = os.environ.get("MAX_BOT_TOKEN")
MAX_ROOT_CA = os.environ.get("MAX_ROOT_CA_PATH")
MAX_CHANNEL_ID = os.environ.get("MAX_CHANNEL_ID")
VK_TOKEN = os.environ.get("VK_ACCESS_TOKEN")
VK_GROUP_ID = int(os.environ.get("VK_GROUP_ID", "211303526"))
VK_API_VERSION = "5.199"

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "Holy-ganka/1")
GITHUB_BRANCH = os.environ.get("GITHUB_REF_NAME", "main")
STATE_PATH = "data/state.json"

DRY_RUN = os.environ.get("DRY_RUN", "0").lower() in {"1", "true", "yes"}
AUTOPUBLISH_ENABLED = os.environ.get("AUTOPUBLISH_ENABLED", "false").lower() in {"1", "true", "yes"}

def max_get(path, params=None):
    response = requests.get(
        f"https://platform-api2.max.ru{path}",
        headers={"Authorization": MAX_TOKEN, "Accept": "application/json"},
        params=params,
        timeout=30,
        verify=MAX_ROOT_CA,
    )
    if not response.ok:
        print("MAX API error:", response.status_code, response.text[:1000])
    response.raise_for_status()
    return response.json()

def vk_post(message_text, source_id):
    guid = hashlib.sha256(f"max-to-vk:{source_id}".encode("utf-8")).hexdigest()[:32]
    response = requests.post(
        "https://api.vk.ru/method/wall.post",
        headers={"Authorization": f"Bearer {VK_TOKEN}"},
        data={
            "v": VK_API_VERSION,
            "owner_id": -VK_GROUP_ID,
            "from_group": 1,
            "message": message_text,
            "guid": guid,
        },
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        error = payload["error"]
        raise RuntimeError(
            f"VK wall.post error {error.get('error_code')}: {error.get('error_msg')}"
        )
    result = payload.get("response") or {}
    post_id = result.get("post_id")
    if not post_id:
        raise RuntimeError("VK did not return a post_id after wall.post.")
    return post_id

def github_state_url():
    return f"https://api.github.com/repos/{GITHUB_REPOSITORY}/contents/{STATE_PATH}"

def github_headers():
    if not GITHUB_TOKEN:
        raise RuntimeError("GITHUB_TOKEN is not available; cannot safely persist deduplication state.")
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

def load_state():
    response = requests.get(
        github_state_url(),
        headers=github_headers(),
        params={"ref": GITHUB_BRANCH},
        timeout=30,
    )
    response.raise_for_status()
    item = response.json()
    raw = base64.b64decode(item["content"])
    return json.loads(raw.decode("utf-8")), item["sha"]

def save_state(state, current_sha, source_id):
    encoded = base64.b64encode(
        (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    ).decode("ascii")
    response = requests.put(
        github_state_url(),
        headers=github_headers(),
        json={
            "message": f"Record processed MAX post {source_id}",
            "content": encoded,
            "sha": current_sha,
            "branch": GITHUB_BRANCH,
        },
        timeout=30,
    )
    if not response.ok:
        print("GitHub state update failed:", response.status_code, response.text[:1000])
    response.raise_for_status()
    result = response.json()
    return result["content"]["sha"]

def build_vk_text(message):
    body = message.get("body") or {}
    text = (body.get("text") or "").strip()
    source_url = (message.get("url") or "").strip()
    attachments = body.get("attachments") or []
    media_types = sorted({str(item.get("type")) for item in attachments if item.get("type")})

    if not text:
        text = "Новая публикация в канале MAX."

    if media_types:
        media_label = ", ".join(media_types)
        text += f"\n\nВ исходной публикации есть вложения: {media_label}."

    if source_url:
        text += f"\n\nОригинал в MAX: {source_url}"

    return text

def main():
    required = {
        "MAX_BOT_TOKEN": MAX_TOKEN,
        "MAX_ROOT_CA_PATH": MAX_ROOT_CA,
        "MAX_CHANNEL_ID": MAX_CHANNEL_ID,
        "VK_ACCESS_TOKEN": VK_TOKEN,
        "GITHUB_TOKEN": GITHUB_TOKEN,
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise SystemExit("Missing required settings: " + ", ".join(missing))
    if not os.path.isfile(MAX_ROOT_CA):
        raise SystemExit("The verified MAX root CA file is missing.")
    if not AUTOPUBLISH_ENABLED:
        raise SystemExit("AUTOPUBLISH_ENABLED is false. No posts will be published.")

    state, state_sha = load_state()
    processed_ids = set(state.get("processed_ids", []))
    last_timestamp = int(state.get("last_processed_timestamp", 0))

    history = max_get(
        "/messages",
        {"chat_id": MAX_CHANNEL_ID, "count": 100},
    )
    messages = history.get("messages", [])
    print("Recent MAX messages fetched:", len(messages))

    candidates = []
    for message in messages:
        body = message.get("body") or {}
        mid = body.get("mid")
        if not mid or mid in processed_ids:
            continue
        recipient = message.get("recipient") or {}
        chat_id = recipient.get("chat_id")
        if chat_id is not None and str(chat_id) != str(MAX_CHANNEL_ID):
            continue
        timestamp = int(message.get("timestamp") or 0)
        if timestamp < last_timestamp:
            continue
        candidates.append(message)

    candidates.sort(
        key=lambda item: (
            int(item.get("timestamp") or 0),
            str((item.get("body") or {}).get("mid") or ""),
        )
    )
    print("New source posts detected:", len(candidates))
    if not candidates:
        print("Nothing new. No VK posts were created.")
        return

    for message in candidates:
        body = message.get("body") or {}
        source_id = body["mid"]
        timestamp = int(message.get("timestamp") or 0)
        vk_text = build_vk_text(message)

        if DRY_RUN:
            print("DRY RUN — would publish MAX post:", source_id)
            print("Text preview:", vk_text[:350])
            continue

        print("Publishing MAX post to VK:", source_id)
        vk_post_id = vk_post(vk_text, source_id)
        print("VK post published successfully. VK post ID:", vk_post_id)

        # Persist each success immediately. If a later message fails,
        # already-published source messages will not be sent again.
        state["processed_ids"] = (state.get("processed_ids", []) + [source_id])[-500:]
        state["last_processed_timestamp"] = max(
            int(state.get("last_processed_timestamp", 0)),
            timestamp,
        )
        state_sha = save_state(state, state_sha, source_id)
        processed_ids.add(source_id)
        print("Deduplication state saved.")

        time.sleep(1)

    if DRY_RUN:
        print("Dry run finished. No VK posts were created and state was not changed.")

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
        print("Automation failed:", str(exc))
        raise SystemExit(4) from exc
