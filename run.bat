@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [1/2] Создаю виртуальное окружение .venv...
    python -m venv .venv
    if errorlevel 1 (
        echo Ошибка: не найден Python. Установите Python 3.10+ и добавьте его в PATH.
        pause
        exit /b 1
    )
    echo [2/2] Устанавливаю зависимости из requirements.txt...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo Ошибка при установке зависимостей.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" main.py
pause
