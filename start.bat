@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Rust Drops Farmer - установка
where python >nul 2>nul || (echo Python не найден. Установите Python 3.10+ с python.org и поставьте галочку "Add to PATH". & pause & exit /b 1)
if not exist ".venv\Scripts\pythonw.exe" (
  echo Создаю окружение и ставлю зависимости, это один раз...
  python -m venv .venv || (pause & exit /b 1)
  ".venv\Scripts\python.exe" -m pip install --upgrade pip -q
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt -q || (pause & exit /b 1)
)
start "" ".venv\Scripts\pythonw.exe" app.py %*
exit /b 0
