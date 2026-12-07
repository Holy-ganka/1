import unittest

from app import classify_message


class MessageRoutingTests(unittest.TestCase):
    def test_dialog_is_not_mistaken_for_channel_when_chat_id_exists(self):
        message = {
            "recipient": {
                "chat_type": "dialog",
                "chat_id": 123456,
                "user_id": 987654,
            },
            "sender": {"user_id": 987654},
            "body": {"text": "Проверить каналы"},
        }

        self.assertEqual(classify_message(message), ("dialog", 987654))

    def test_channel_post_routes_to_channel_id(self):
        message = {
            "recipient": {
                "chat_type": "channel",
                "chat_id": -76223426802995,
            },
            "body": {"mid": "mid.example", "text": "Тест"},
        }

        self.assertEqual(classify_message(message), ("channel", -76223426802995))

    def test_group_chat_is_ignored(self):
        message = {
            "recipient": {"chat_type": "chat", "chat_id": 12345},
            "sender": {"user_id": 67890},
            "body": {"text": "обычное сообщение"},
        }

        self.assertEqual(classify_message(message), ("ignore", None))

    def test_missing_sender_in_dialog_is_ignored(self):
        message = {
            "recipient": {"chat_type": "dialog", "chat_id": 12345},
            "body": {"text": "неизвестный отправитель"},
        }

        self.assertEqual(classify_message(message), ("ignore", None))


if __name__ == "__main__":
    unittest.main()
