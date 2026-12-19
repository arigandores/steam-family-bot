"""Авторизация в Steam и автообновление access_token.

Использует публичный IAuthenticationService:
  - один раз логинимся (логин/пароль + Steam Guard) -> получаем refresh_token;
  - refresh_token живёт ~200 дней и хранится в secrets.json;
  - на каждом запуске из refresh_token выписывается свежий access_token
    (метод GenerateAccessTokenForApp), без участия пользователя.

secrets.json не должен попадать в публичный доступ — там refresh_token.
"""
from __future__ import annotations

import base64
import getpass
import json
import logging
import sys
import time
from pathlib import Path
from typing import Optional

import requests
import rsa

from steam_family import SteamAuthError, TransientAuthError
from storage import read_json_tolerant, write_json_atomic

log = logging.getLogger("auth")

AUTH_BASE = "https://api.steampowered.com/IAuthenticationService"

# EAuthSessionGuardType
GUARD_NONE = 1
GUARD_EMAIL_CODE = 2
GUARD_DEVICE_CODE = 3
GUARD_DEVICE_CONFIRMATION = 4
GUARD_EMAIL_CONFIRMATION = 5


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "steam-family-bot/1.0"})
    return s


def _api_get(s: requests.Session, method: str, params: dict) -> dict:
    r = s.get(f"{AUTH_BASE}/{method}/v1/", params=params, timeout=30)
    r.raise_for_status()
    return r.json().get("response", {})


def _api_post(s: requests.Session, method: str, data: dict) -> dict:
    r = s.post(f"{AUTH_BASE}/{method}/v1/", data=data, timeout=30)
    r.raise_for_status()
    return r.json().get("response", {})


def jwt_exp(token: str) -> int:
    """Достаёт exp (unix) из JWT без проверки подписи."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return int(data.get("exp", 0))
    except Exception:  # noqa: BLE001
        return 0


def _to_int(value) -> int:
    """int() для значений из secrets.json: пустое/битое -> 0 (не падаем)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _brief(r: requests.Response) -> str:
    """Короткая причина отказа Steam для лога (без тела с токенами)."""
    eresult = r.headers.get("x-eresult", "?")
    msg = r.headers.get("x-error_message", "")
    return f"HTTP {r.status_code}, eresult={eresult}" + (f", {msg}" if msg else "")


_EXPIRED_MSG = (
    "Не удалось обновить access_token — refresh_token истёк или отозван "
    "(или сменён пароль). Перелогинься один раз: запусти python bot.py в терминале."
)


def generate_access_token(refresh_token: str, steamid: str) -> dict:
    """Выписывает свежий access_token из refresh_token.

    Возвращает {"access_token": ..., "refresh_token": ... | None}
    (refresh_token присутствует, если Steam решил его обновить).

    Ошибки разделены:
      - SteamAuthError    -> refresh_token недействителен, нужен перелогин;
      - TransientAuthError -> временный сбой (сеть/5xx), поможет повтор.
    """
    s = _session()
    try:
        r = s.post(
            f"{AUTH_BASE}/GenerateAccessTokenForApp/v1/",
            data={"refresh_token": refresh_token, "steamid": steamid},
            timeout=30,
        )
    except requests.RequestException as e:
        raise TransientAuthError(f"Сеть недоступна при обновлении токена: {e}") from e

    # 429 и 5xx — временные проблемы на стороне Steam, перелогин не поможет
    if r.status_code == 429 or r.status_code >= 500:
        raise TransientAuthError(
            f"Steam временно не обновил токен ({_brief(r)})."
        )
    # Протухший/отозванный refresh_token Steam отдаёт как 400/401/403
    if r.status_code in (400, 401, 403):
        raise SteamAuthError(f"{_EXPIRED_MSG} [{_brief(r)}]")

    try:
        resp = r.json().get("response", {})
    except ValueError:
        resp = {}
    at = resp.get("access_token")
    if not at:
        # 200 с пустым телом — тоже признак недействительного refresh_token
        raise SteamAuthError(f"{_EXPIRED_MSG} [{_brief(r)}, пустой ответ]")
    return {"access_token": at, "refresh_token": resp.get("refresh_token")}


# --------------------------------------------------------------------------- #
#  Интерактивный логин (вызывается из bot.py при отсутствии токена)           #
# --------------------------------------------------------------------------- #
def _encrypt_password(s: requests.Session, account_name: str, password: str):
    resp = _api_get(
        s, "GetPasswordRSAPublicKey", {"account_name": account_name}
    )
    mod = int(resp["publickey_mod"], 16)
    exp = int(resp["publickey_exp"], 16)
    pub = rsa.PublicKey(mod, exp)
    enc = rsa.encrypt(password.encode("utf-8"), pub)
    return base64.b64encode(enc).decode(), resp["timestamp"]


def interactive_login(
    account_name: str,
    password: str,
    code_provider=input,
) -> dict:
    """Полный флоу логина. Возвращает {steamid, refresh_token, access_token}.

    code_provider — функция, которая вернёт код Steam Guard (по умолчанию input()).
    """
    s = _session()
    enc_pw, ts = _encrypt_password(s, account_name, password)

    begin = _api_post(
        s,
        "BeginAuthSessionViaCredentials",
        {
            "account_name": account_name,
            "encrypted_password": enc_pw,
            "encryption_timestamp": ts,
            "persistence": 1,  # persistent
            # MobileApp (3): Steam разрешает обновление access_token через
            # GenerateAccessTokenForApp только мобильным refresh_token'ам;
            # web-токены ("Community") получают AccessDenied (eresult 15).
            "platform_type": 3,
            "website_id": "Mobile",
            "device_friendly_name": "steam-family-bot",
        },
    )
    if not begin or "client_id" not in begin:
        raise SteamAuthError(
            f"Логин отклонён (проверь логин/пароль). Ответ Steam: {begin}"
        )

    client_id = begin["client_id"]
    request_id = begin["request_id"]
    steamid = str(begin.get("steamid", ""))
    interval = float(begin.get("interval", 5) or 5)
    confirmations = [
        c.get("confirmation_type") for c in begin.get("allowed_confirmations", [])
    ]
    log.info("Сессия начата, требуемые подтверждения: %s", confirmations)

    # Steam Guard: код по email/в приложении
    if GUARD_EMAIL_CODE in confirmations:
        code = code_provider("Введи код Steam Guard из письма (email): ").strip()
        _submit_guard_code(s, client_id, steamid, code, GUARD_EMAIL_CODE)
    elif GUARD_DEVICE_CODE in confirmations:
        code = code_provider(
            "Введи код Steam Guard из приложения (мобильный аутентификатор): "
        ).strip()
        _submit_guard_code(s, client_id, steamid, code, GUARD_DEVICE_CODE)
    elif GUARD_DEVICE_CONFIRMATION in confirmations:
        print(">> Подтверди вход в мобильном приложении Steam, затем жди...")
    elif GUARD_EMAIL_CONFIRMATION in confirmations:
        print(">> Подтверди вход по ссылке в письме, затем жди...")
    # GUARD_NONE / пусто — сразу к опросу

    # Опрос статуса до получения токенов
    deadline = time.time() + 180
    while time.time() < deadline:
        poll = _api_post(
            s,
            "PollAuthSessionStatus",
            {"client_id": client_id, "request_id": request_id},
        )
        if poll.get("refresh_token"):
            return {
                "steamid": steamid or poll.get("account_name", ""),
                "refresh_token": poll["refresh_token"],
                "access_token": poll.get("access_token", ""),
            }
        if poll.get("new_client_id"):
            client_id = poll["new_client_id"]
        time.sleep(interval)

    raise SteamAuthError("Истекло время ожидания подтверждения входа.")


def _submit_guard_code(
    s: requests.Session, client_id, steamid: str, code: str, code_type: int
) -> None:
    _api_post(
        s,
        "UpdateAuthSessionWithSteamGuardCode",
        {
            "client_id": client_id,
            "steamid": steamid,
            "code": code,
            "code_type": code_type,
        },
    )


def can_prompt() -> bool:
    """True, если есть интерактивная консоль (можно спросить логин/пароль).

    Под Планировщиком задач stdin не является TTY — там логин невозможен.
    """
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except Exception:  # noqa: BLE001
        return False


def perform_interactive_login(secrets_path: Path) -> dict:
    """Спрашивает логин/пароль/Steam Guard в консоли и сохраняет secrets.json.

    Возвращает обновлённый словарь secrets.
    """
    print("\n=== Требуется вход в Steam (один раз) ===")
    account = input("Steam логин (account name, не email): ").strip()
    password = getpass.getpass("Пароль (ввод скрыт): ")
    result = interactive_login(account, password)

    secrets_path = Path(secrets_path)
    secrets: dict = read_json_tolerant(secrets_path) or {}
    secrets.update(
        {
            "steamid": result["steamid"],
            "refresh_token": result["refresh_token"],
            "access_token": result.get("access_token", ""),
            "access_token_exp": jwt_exp(result.get("access_token", "")),
        }
    )
    write_json_atomic(secrets_path, secrets)
    print(f"Готово! Вход выполнен, SteamID: {result['steamid']}\n")
    return secrets


# --------------------------------------------------------------------------- #
#  Менеджер токенов — используется ботом на каждом запуске                     #
# --------------------------------------------------------------------------- #
class TokenManager:
    """Гарантирует валидный access_token, обновляя его из refresh_token."""

    REFRESH_BUFFER = 600  # обновляем за 10 минут до истечения

    def __init__(self, secrets_path: Path, config_steam: dict):
        self.path = Path(secrets_path)
        self.cfg = config_steam or {}
        # Битый/пустой secrets.json не должен ронять бота: считаем, что входа
        # не было -> SteamAuthError -> логин (вручную) или алерт (Планировщик).
        self.data: dict = read_json_tolerant(self.path) or {}

    def _save(self) -> None:
        write_json_atomic(self.path, self.data)

    @property
    def steamid(self) -> str:
        return str(self.data.get("steamid") or self.cfg.get("steamid") or "")

    def ensure_access_token(self, force: bool = False) -> str:
        """Возвращает валидный access_token (обновляя при необходимости).

        force=True пропускает локальный кэш: нужен, когда Steam отверг токен,
        чей сохранённый exp ещё в будущем (отозван/повреждён в secrets.json).
        """
        refresh_token = self.data.get("refresh_token")

        # Режим без логина: ручной токен из config.json (legacy)
        if not refresh_token:
            manual = (self.cfg.get("access_token") or "").strip()
            if manual and not manual.startswith("ВСТАВЬ"):
                log.info("refresh_token не найден — использую ручной access_token.")
                return manual
            raise SteamAuthError(
                "Нет refresh_token. Запусти python bot.py в терминале и "
                "залогинься один раз."
            )

        # Кэш ещё валиден?
        cached = self.data.get("access_token")
        exp = _to_int(self.data.get("access_token_exp"))
        if not force and cached and exp - time.time() > self.REFRESH_BUFFER:
            return cached

        # Обновляем из refresh_token
        log.info("access_token истёк/отсутствует — обновляю из refresh_token.")
        result = generate_access_token(refresh_token, self.steamid)
        self.data["access_token"] = result["access_token"]
        self.data["access_token_exp"] = jwt_exp(result["access_token"])
        if result.get("refresh_token"):
            self.data["refresh_token"] = result["refresh_token"]  # Steam обновил
        self._save()
        log.info("access_token обновлён, действует до %s (unix).",
                 self.data["access_token_exp"])
        return self.data["access_token"]
