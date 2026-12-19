"""Надёжное чтение/запись JSON-файлов бота (state.json, secrets.json).

- Запись атомарная: сначала во временный файл рядом, затем os.replace.
  Если процесс убьют / выключат ПК посреди записи, старый файл останется целым,
  а не обрезанным (обрезанный JSON раньше ронял бота на каждом запуске).
- Чтение «терпимое»: битый/пустой файл не роняет бота, а откладывается
  в <имя>.broken-<время> и считается отсутствующим.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

log = logging.getLogger("storage")


def write_json_atomic(path: Path, data: dict) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json_tolerant(path: Path) -> dict | None:
    """Читает JSON-объект. None — если файла нет или он повреждён.

    Повреждённый файл переименовывается в <имя>.broken-<unix-время>, чтобы
    его можно было посмотреть, а бот пошёл по пути «файла нет».
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"ожидался JSON-объект, получен {type(data).__name__}")
        return data
    except (ValueError, UnicodeDecodeError) as e:
        backup = path.with_name(f"{path.name}.broken-{int(time.time())}")
        try:
            os.replace(path, backup)
            where = f"отложен в {backup.name}"
        except OSError:
            where = "отложить не удалось"
        log.error("%s повреждён (%s) — %s, считаю его отсутствующим.",
                  path.name, e, where)
        return None
