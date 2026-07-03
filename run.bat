@echo off
REM Запуск бота Планировщиком задач Windows.
REM Флаг --scheduled запрещает интерактивный логин (некому вводить пароль).
cd /d "%~dp0"
python bot.py --scheduled
