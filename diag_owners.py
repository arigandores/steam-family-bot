"""Диагностика: разбивка игр семейной библиотеки по владельцам."""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from steam_auth import TokenManager
from steam_family import SteamFamilyClient

ROOT = Path(__file__).resolve().parent
cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
steam_cfg = cfg["steam"]
names_map = cfg.get("member_names", {})

tokens = TokenManager(ROOT / "secrets.json", steam_cfg)
steam = SteamFamilyClient(tokens.ensure_access_token())
my_steamid = tokens.steamid
gid = (steam_cfg.get("family_groupid") or "").strip()
if not gid:
    gid = steam.resolve_family_groupid(my_steamid)
print(f"family_groupid: {gid}")

apps = steam.get_shared_apps(gid, include_free=steam_cfg.get("include_free", False))
print(f"Всего игр в семейной библиотеке: {len(apps)}\n")

per_owner: Counter[str] = Counter()
for a in apps:
    for sid in a.owner_steamids:
        per_owner[sid] += 1

print("Разбивка по владельцам:")
for sid, cnt in per_owner.most_common():
    name = names_map.get(sid) or steam.resolve_name(sid)
    mine = "  <- ты" if sid == my_steamid else ""
    print(f"  {sid}  {name:<30} {cnt} игр{mine}")

print(f"\nУникальных владельцев: {len(per_owner)}")

# Пара примеров чужих игр для наглядности
others = [a for a in apps if my_steamid not in a.owner_steamids]
print(f"Игр, где тебя НЕТ среди владельцев: {len(others)}")
for a in others[:5]:
    owners = ", ".join(names_map.get(s) or steam.resolve_name(s) for s in a.owner_steamids)
    print(f"  - {a.name} ({owners})")
