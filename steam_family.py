"""Клиент к внутреннему Steam IFamilyGroupsService.

Получает список игр, расшаренных в семейной группе Steam,
и резолвит ники участников по их SteamID64.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

import requests

log = logging.getLogger("steam")

API_BASE = "https://api.steampowered.com/IFamilyGroupsService"


class SteamAuthError(RuntimeError):
    """access_token недействителен или истёк."""


class TransientAuthError(RuntimeError):
    """Временный сбой (сеть/429/5xx) — перелогин НЕ нужен, поможет повтор."""


@dataclass
class SharedApp:
    appid: int
    name: str
    owner_steamids: list[str]
    rt_time_acquired: int = 0  # unix-время попадания игры в семейную библиотеку


class SteamFamilyClient:
    def __init__(self, access_token: str, timeout: int = 30):
        if not access_token or access_token.startswith("ВСТАВЬ"):
            raise SteamAuthError("access_token не задан в config.json")
        self.access_token = access_token
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "steam-family-bot/1.0"})
        self._name_cache: dict[str, str] = {}

    def _get(self, method: str, params: dict) -> dict:
        url = f"{API_BASE}/{method}/v1/"
        params = {"access_token": self.access_token, **params}
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise TransientAuthError(f"Сеть недоступна ({method}): {e}") from e
        if resp.status_code in (401, 403):
            raise SteamAuthError(
                f"Steam вернул {resp.status_code} на {method}: access_token "
                "истёк или отозван."
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientAuthError(f"Steam вернул {resp.status_code} на {method}.")
        resp.raise_for_status()
        try:
            return resp.json().get("response", {})
        except ValueError as e:
            raise TransientAuthError(f"Steam вернул не-JSON на {method}.") from e

    def resolve_family_groupid(self, steamid: str) -> str:
        """Определяет family_groupid пользователя по его SteamID64."""
        data = self._get("GetFamilyGroupForUser", {"steamid": steamid})
        if data.get("is_not_member_of_any_group"):
            raise RuntimeError(
                f"SteamID {steamid} не состоит ни в одной семейной группе."
            )
        gid = data.get("family_groupid")
        if not gid:
            raise RuntimeError(
                f"Не удалось определить family_groupid. Ответ Steam: {data}"
            )
        log.info("family_groupid определён: %s", gid)
        return str(gid)

    def get_shared_apps(
        self, family_groupid: str, include_free: bool = False
    ) -> list[SharedApp]:
        """Возвращает список игр, доступных в семейной библиотеке."""
        data = self._get(
            "GetSharedLibraryApps",
            {
                "family_groupid": family_groupid,
                "include_own": "true",
                "include_excluded": "true",
                "include_free": "true" if include_free else "false",
                "max_apps": 5000,
                "language": "russian",
            },
        )
        apps: list[SharedApp] = []
        for a in data.get("apps", []):
            appid = a.get("appid")
            if appid is None:
                continue
            owners = [str(s) for s in a.get("owner_steamids", [])]
            apps.append(
                SharedApp(
                    appid=int(appid),
                    name=a.get("name") or f"App {appid}",
                    owner_steamids=owners,
                    rt_time_acquired=int(a.get("rt_time_acquired") or 0),
                )
            )
        log.info("Получено игр из семейной библиотеки: %d", len(apps))
        return apps

    def resolve_name(self, steamid: str) -> str:
        """Резолвит ник по SteamID64 через публичный профиль (без API-ключа)."""
        if steamid in self._name_cache:
            return self._name_cache[steamid]
        name = steamid
        try:
            r = self.session.get(
                f"https://steamcommunity.com/profiles/{steamid}/?xml=1",
                timeout=self.timeout,
            )
            m = re.search(r"<steamID><!\[CDATA\[(.*?)\]\]></steamID>", r.text)
            if m:
                name = m.group(1).strip() or steamid
        except requests.RequestException as e:
            log.warning("Не удалось получить ник для %s: %s", steamid, e)
        self._name_cache[steamid] = name
        return name
