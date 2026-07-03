"""Помощник: показывает chat_id всех чатов, где бот видел сообщения.

Запуск:
    python get_chat_id.py            # берёт токен из config.json
    python get_chat_id.py <TOKEN>    # или передай токен аргументом

Перед запуском: добавь бота в группу и отправь там любое сообщение
(если у бота включён privacy mode — отправь команду /test@имя_бота
или сделай бота админом группы).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import requests

# Консоль Windows часто в cp1250/cp866 и падает на кириллице — форсим UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent


def get_token() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1].strip()
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    return cfg["telegram"]["bot_token"].strip()


def main() -> int:
    token = get_token()
    if not token or token.startswith("ТОКЕН"):
        print("Не задан bot_token (в config.json или аргументом).")
        return 1

    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
    data = r.json()
    if not data.get("ok"):
        print("Ошибка Telegram:", data)
        return 1

    seen: dict[int, str] = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat")
        if not chat:
            continue
        cid = chat["id"]
        title = chat.get("title") or chat.get("username") or chat.get("first_name", "")
        seen[cid] = f"{chat.get('type'):<10} {title}"

    if not seen:
        print(
            "Чатов не найдено. Убедись, что:\n"
            "  1) бот добавлен в группу;\n"
            "  2) в группе отправлено сообщение ПОСЛЕ добавления бота;\n"
            "  3) бот видит сообщения (privacy off через @BotFather /setprivacy,\n"
            "     либо отправь команду /test@имя_бота, либо сделай бота админом).\n"
            "Затем запусти скрипт ещё раз."
        )
        return 0

    print("Найденные чаты (chat_id  ->  тип  название):\n")
    for cid, info in seen.items():
        print(f"  {cid}\t{info}")
    print("\nСкопируй нужный chat_id в config.json -> telegram.chat_id")
    return 0


if __name__ == "__main__":
    sys.exit(main())
