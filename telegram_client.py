"""Минимальный клиент Telegram Bot API (sendMessage / sendPhoto)."""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("telegram")


class TelegramClient:
    def __init__(self, bot_token: str, chat_id: str, timeout: int = 30):
        if not bot_token or bot_token.startswith("ТОКЕН"):
            raise RuntimeError("bot_token не задан в config.json")
        self.base = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = chat_id
        self.timeout = timeout
        self.session = requests.Session()

    def _post(self, method: str, payload: dict) -> dict:
        for attempt in range(4):
            resp = self.session.post(
                f"{self.base}/{method}", json=payload, timeout=self.timeout
            )
            data = resp.json()
            if data.get("ok"):
                return data
            # 429 — слишком частые запросы: ждём retry_after и повторяем
            if resp.status_code == 429:
                retry = data.get("parameters", {}).get("retry_after", 2)
                log.warning("Telegram 429, ждём %s c", retry)
                time.sleep(retry + 1)
                continue
            raise RuntimeError(f"Telegram {method} ошибка: {data}")
        raise RuntimeError(f"Telegram {method}: исчерпаны попытки (rate limit)")

    def send_message(self, text: str, disable_notification: bool = False) -> None:
        self._post(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
                "disable_notification": disable_notification,
            },
        )

    def send_photo(
        self, photo_url: str, caption: str, disable_notification: bool = False
    ) -> None:
        self._post(
            "sendPhoto",
            {
                "chat_id": self.chat_id,
                "photo": photo_url,
                "caption": caption,
                "parse_mode": "HTML",
                "disable_notification": disable_notification,
            },
        )
