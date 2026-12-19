"""Steam Family -> Telegram бот.

Проверяет, появились ли новые игры в семейной библиотеке Steam,
и постит их в Telegram-канал. Запускать по расписанию (Планировщик Windows).

Оптимизация под большие библиотеки (~5к игр):
  - один HTTP-запрос отдаёт всю библиотеку (инкрементального API у Steam нет);
  - новинки детектятся по полю rt_time_acquired (время добавления), а не диффом
    всего списка каждый раз;
  - первый запуск создаёт baseline и НЕ постит существующие игры в канал.
"""
from __future__ import annotations

import html
import json
import logging
import os
import sys
from pathlib import Path

from steam_auth import (
    TokenManager,
    can_prompt,
    perform_interactive_login,
)
from steam_family import (
    SharedApp,
    SteamAuthError,
    SteamFamilyClient,
    TransientAuthError,
)
from storage import read_json_tolerant, write_json_atomic
from telegram_client import TelegramClient

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
SECRETS_PATH = ROOT / "secrets.json"

# Консоль Windows часто в cp1250/cp866 и падает на кириллице в логах — форсим UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(ROOT / "bot.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("bot")


def load_json(path: Path, default: dict | None = None) -> dict:
    if not path.exists():
        return default if default is not None else {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_state() -> dict:
    # Битый state.json не роняет бота: он откладывается, и создаётся новый
    # baseline без постов (это безопасно — в канал ничего лишнего не уйдёт).
    return read_json_tolerant(STATE_PATH) or {}


def save_state(state: dict) -> None:
    write_json_atomic(STATE_PATH, state)


def member_name(client: SteamFamilyClient, names_map: dict, steamid: str) -> str:
    return names_map.get(steamid) or client.resolve_name(steamid)


def format_caption(app: SharedApp, owners: str) -> str:
    name = html.escape(app.name)
    url = f"https://store.steampowered.com/app/{app.appid}"
    return (
        f"🎮 <b>Новая игра в семейной библиотеке!</b>\n\n"
        f"<b>{name}</b>\n"
        f"Добавил: {html.escape(owners)}\n\n"
        f"<a href=\"{url}\">Открыть в Steam</a>"
    )


def detect_new(apps: list[SharedApp], state: dict) -> tuple[list[SharedApp], int]:
    """Возвращает (новые игры, новый last_acquired_ts).

    Новинка = appid ещё не встречался И время добавления > last_acquired_ts.
    Двойная проверка: rt_time_acquired ловит дельту дёшево, set appid страхует
    от игр с пустым таймстемпом.
    """
    known = set(state.get("known_appids", []))
    last_ts = int(state.get("last_acquired_ts", 0))

    new_apps = []
    for app in apps:
        if app.appid in known:
            continue
        if last_ts and app.rt_time_acquired and app.rt_time_acquired <= last_ts:
            # старая игра, просто отсутствовавшая в known (миграция/сбой стейта)
            continue
        new_apps.append(app)

    max_ts = max([a.rt_time_acquired for a in apps] + [last_ts], default=0)
    new_apps.sort(key=lambda a: a.rt_time_acquired)
    return new_apps, max_ts


def scheduled_mode() -> bool:
    """True, если запуск под Планировщиком (логин спрашивать НЕЛЬЗЯ).

    Определяется явно — флагом --scheduled или переменной окружения,
    а не только по isatty() (скрытое консольное окно тоже бывает TTY).
    """
    return "--scheduled" in sys.argv or os.environ.get(
        "STEAM_FAMILY_BOT_SCHEDULED"
    ) in ("1", "true", "True")


def maybe_alert_auth(tg_cfg: dict, state: dict, manual: bool) -> None:
    """Шлёт в Telegram уведомление о протухшем токене — не чаще одного раза.

    Флаг auth_alert_sent в state.json защищает от спама при запуске раз в N минут.
    """
    if state.get("auth_alert_sent"):
        return
    how = (
        "Запусти <code>python bot.py</code> в терминале и введи данные Steam."
        if not manual
        else "Перелогинься: <code>python bot.py</code>."
    )
    text = (
        "⚠️ <b>Steam-токен истёк</b>\n\n"
        "Бот не может проверять новые игры в семейной библиотеке.\n"
        f"Нужен разовый вход в Steam. {how}"
    )
    try:
        TelegramClient(tg_cfg["bot_token"], tg_cfg["chat_id"]).send_message(text)
        log.info("В Telegram отправлено уведомление о протухшем токене.")
    except Exception as e:  # noqa: BLE001 — алерт не должен ронять бота
        # Флаг НЕ ставим: следующий запуск попробует отправить ещё раз
        log.warning("Не удалось отправить Telegram-уведомление: %s", e)
        return
    state["auth_alert_sent"] = True
    save_state(state)


def alert_crash(err: BaseException) -> None:
    """Сообщает в Telegram о необработанной ошибке — один раз до починки.

    Без этого бот под Планировщиком (скрытое окно) мог «молча» падать неделями:
    трейсбек уходил в невидимую консоль, а в bot.log не попадало ничего.
    Сам никогда не бросает исключений.
    """
    try:
        state = load_state()
        if state.get("error_alert_sent"):
            return
        tg_cfg = load_json(CONFIG_PATH)["telegram"]
        text = (
            "❌ <b>Steam Family бот упал</b>\n\n"
            f"<code>{html.escape(type(err).__name__)}: "
            f"{html.escape(str(err))[:500]}</code>\n\n"
            "Подробности — в <code>bot.log</code> рядом с ботом."
        )
        TelegramClient(tg_cfg["bot_token"], tg_cfg["chat_id"]).send_message(text)
        state["error_alert_sent"] = True
        save_state(state)
        log.info("В Telegram отправлено уведомление о падении.")
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось отправить уведомление о падении: %s", e)


def main() -> int:
    if not CONFIG_PATH.exists():
        log.error("Нет config.json — скопируй config.example.json и заполни.")
        return 2

    cfg = load_json(CONFIG_PATH)
    steam_cfg = cfg["steam"]
    tg_cfg = cfg["telegram"]
    names_map = cfg.get("member_names", {})

    # state грузим заранее — нужен флаг анти-спама для Telegram-алерта
    state = load_state()
    is_scheduled = scheduled_mode()
    # логин можно спрашивать только при ручном запуске И при наличии консоли
    allow_login = (not is_scheduled) and can_prompt()

    # Получаем валидный access_token (авто-обновление из refresh_token)
    tokens = TokenManager(SECRETS_PATH, steam_cfg)

    def login_and_get_token() -> str | None:
        """Интерактивный вход в Steam. Возвращает access_token или None."""
        nonlocal tokens
        try:
            perform_interactive_login(SECRETS_PATH)
        except Exception as le:  # noqa: BLE001
            log.error("Логин не удался: %s", le)
            return None
        tokens = TokenManager(SECRETS_PATH, steam_cfg)
        try:
            return tokens.ensure_access_token()
        except (SteamAuthError, TransientAuthError) as e:
            log.error("%s", e)
            return None

    try:
        access_token = tokens.ensure_access_token()
    except TransientAuthError as e:
        # Временно (сеть/5xx) — просто пропускаем запуск, следующий повторит
        log.warning("Временный сбой авторизации, повтор на следующем запуске: %s", e)
        return 4
    except SteamAuthError as e:
        # refresh_token истёк/отсутствует — нужен вход
        if allow_login:
            log.warning("Нужен вход в Steam — запускаю интерактивный логин.")
            access_token = login_and_get_token()
            if access_token is None:
                return 3
        else:
            # Планировщик/без консоли — некому ввести пароль: алерт в Telegram
            log.error("%s", e)
            maybe_alert_auth(tg_cfg, state, manual=False)
            return 3

    steam = SteamFamilyClient(access_token)

    def steam_call(fn):
        """Вызов Steam API с одной повторной попыткой при 401/403.

        fn(client) — функция, дергающая нужный метод клиента; аргументы
        вычисляются на каждой попытке (после релогина steamid мог смениться).
        Кэшированный access_token может быть отвергнут Steam раньше своего
        локального exp (отозван/повреждён) — тогда форсим обновление из
        refresh_token и повторяем. Если мёртв и refresh_token: при ручном
        запуске предлагаем интерактивный логин, под Планировщиком наружу
        уйдёт SteamAuthError (алерт в Telegram).
        """
        nonlocal steam
        try:
            return fn(steam)
        except SteamAuthError:
            log.warning(
                "Steam отверг access_token — форсирую обновление из refresh_token."
            )
            try:
                token = tokens.ensure_access_token(force=True)
            except SteamAuthError:
                if not allow_login:
                    raise
                log.warning(
                    "refresh_token недействителен — запускаю интерактивный логин."
                )
                token = login_and_get_token()
                if token is None:
                    raise
            steam = SteamFamilyClient(token)
            return fn(steam)

    # family_groupid: из конфига или резолвим по steamid
    family_groupid = (steam_cfg.get("family_groupid") or "").strip()
    if not family_groupid:
        try:
            # tokens.steamid читаем в момент вызова — после релогина он свежий
            family_groupid = steam_call(
                lambda c: c.resolve_family_groupid(tokens.steamid)
            )
        except TransientAuthError as e:
            log.warning("Временный сбой авторизации, повтор на следующем запуске: %s", e)
            return 4
        except SteamAuthError as e:
            log.error("%s", e)
            maybe_alert_auth(tg_cfg, state, manual=allow_login)
            return 3

    try:
        apps = steam_call(
            lambda c: c.get_shared_apps(
                family_groupid, include_free=steam_cfg.get("include_free", False)
            )
        )
    except TransientAuthError as e:
        log.warning("Временный сбой авторизации, повтор на следующем запуске: %s", e)
        return 4
    except SteamAuthError as e:
        log.error("%s", e)
        maybe_alert_auth(tg_cfg, state, manual=allow_login)
        return 3

    # Steam принял токен (данные получены) — снимаем флаги тревоги, если были
    if state.get("auth_alert_sent") or state.get("error_alert_sent"):
        state["auth_alert_sent"] = False
        state["error_alert_sent"] = False
        save_state(state)

    # Семья сменилась (перелогин в другой аккаунт/группу) — старый baseline
    # неприменим: без сброса вся библиотека новой семьи уедет в канал «новинками»
    if state.get("family_groupid") and str(state["family_groupid"]) != str(
        family_groupid
    ):
        log.warning(
            "family_groupid изменился (%s -> %s) — пересоздаю baseline без постов.",
            state["family_groupid"],
            family_groupid,
        )
        state = {}

    first_run = "known_appids" not in state

    new_apps, max_ts = detect_new(apps, state)

    if first_run:
        # baseline: запоминаем текущее, ничего не постим
        save_state(
            {
                "known_appids": sorted(a.appid for a in apps),
                "last_acquired_ts": max_ts,
                "family_groupid": family_groupid,
            }
        )
        log.info(
            "Baseline создан: %d игр зафиксировано, посты не отправлялись.",
            len(apps),
        )
        return 0

    if not new_apps:
        log.info("Новых игр нет.")
        # всё равно обновим стейт (известные appid могли измениться вниз)
        state["known_appids"] = sorted(a.appid for a in apps)
        state["last_acquired_ts"] = max_ts
        save_state(state)
        return 0

    log.info("Найдено новых игр: %d", len(new_apps))
    tg = TelegramClient(tg_cfg["bot_token"], tg_cfg["chat_id"])
    send_images = tg_cfg.get("send_images", True)
    silent = tg_cfg.get("disable_notification", False)

    known = set(state.get("known_appids", []))
    posted = 0
    for app in new_apps:
        owners = ", ".join(
            member_name(steam, names_map, sid) for sid in app.owner_steamids
        ) or "—"
        caption = format_caption(app, owners)
        try:
            sent = False
            if send_images:
                img = (
                    "https://cdn.cloudflare.steamstatic.com/steam/apps/"
                    f"{app.appid}/header.jpg"
                )
                try:
                    tg.send_photo(img, caption, disable_notification=silent)
                    sent = True
                except Exception as e:  # noqa: BLE001
                    # У новых/бета/PTS-приложений обложки часто ещё нет
                    # ("failed to get HTTP URL content") — шлём текстом.
                    log.warning("Обложка для %s (%s) недоступна, шлю текстом: %s",
                                app.name, app.appid, e)
            if not sent:
                tg.send_message(caption, disable_notification=silent)
            posted += 1
        except Exception as e:  # noqa: BLE001 — не теряем прогресс из-за одной игры
            log.error("Не удалось запостить %s (%s): %s", app.name, app.appid, e)
            continue
        # отмечаем как известную сразу после успешного поста (защита от дублей)
        known.add(app.appid)
        state["known_appids"] = sorted(known)
        state["last_acquired_ts"] = max(
            state.get("last_acquired_ts", 0), app.rt_time_acquired
        )
        save_state(state)

    # финальная синхронизация известных appid с актуальной библиотекой
    state["known_appids"] = sorted(set(state["known_appids"]) | {a.appid for a in apps})
    state["last_acquired_ts"] = max_ts
    save_state(state)
    log.info("Готово. Запощено: %d/%d", posted, len(new_apps))
    return 0


def run() -> int:
    """Точка входа: любая необработанная ошибка попадает в bot.log и Telegram."""
    try:
        return main()
    except KeyboardInterrupt:
        log.warning("Прервано пользователем.")
        return 130
    except Exception as e:  # noqa: BLE001
        log.exception("Бот упал с необработанной ошибкой: %s", e)
        alert_crash(e)
        return 1


if __name__ == "__main__":
    sys.exit(run())
