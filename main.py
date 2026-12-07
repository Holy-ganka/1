
import os
import requests
import certifi
token = os.environ["MAX_BOT_TOKEN"]

response = requests.get(
    "https://platform-api2.max.ru/updates",
    headers={"Authorization": token},
    params={"limit": 100, "timeout": 0},
   timeout=30,
verify=certifi.where()
)

response.raise_for_status()
data = response.json()

print("Ответ MAX API:")

for update in data.get("updates", []):
    if update.get("chat_id"):
        print(
            "Тип события:", update.get("update_type"),
            "ID канала:", update.get("chat_id"),
            "Канал:", update.get("is_channel")
        )

print("Маркер:", data.get("marker"))
