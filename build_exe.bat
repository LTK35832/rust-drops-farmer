@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Rust Drops Farmer - сборка установщика
echo ============================================================
echo  Сборка RustDropsFarmer_Setup.exe
echo  Python и Inno Setup нужны только на этом ПК. Установщик потом
echo  можно запускать на любом Windows 10/11 без Python.
echo ============================================================
where python >nul 2>nul || (echo Python не найден. Установите Python 3.10+ с python.org ^(галочка Add to PATH^) и запустите снова. & pause & exit /b 1)
if not exist ".venv\Scripts\python.exe" (
  echo [1/6] Создаю окружение...
  python -m venv .venv || (pause & exit /b 1)
)
echo [2/6] Ставлю зависимости...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt pyinstaller -q || (pause & exit /b 1)
".venv\Scripts\python.exe" -c "from version import VERSION; print(VERSION)" > ver.tmp
set /p VER=<ver.tmp
del ver.tmp
echo Версия: %VER%
if exist installer_out rmdir /s /q installer_out
echo [3/6] Делаю иконку...
".venv\Scripts\python.exe" make_icon.py
echo [4/6] Собираю программу...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --windowed --name RustDropsFarmer --icon icon.ico --collect-all playwright --hidden-import pystray._win32 --hidden-import PIL.ImageTk app.py || (pause & exit /b 1)

echo [5/6] Ищу Inno Setup...
set "ISCC="
for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
if not defined ISCC (
  echo Inno Setup не найден, пробую установить через winget...
  winget install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements
  for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do if exist %%P set "ISCC=%%~P"
)
if not defined ISCC (
  echo.
  echo Не удалось поставить Inno Setup автоматически. Скачайте его с jrsoftware.org/isdl.php,
  echo установите и запустите этот файл ещё раз. Папка dist\RustDropsFarmer уже готова.
  pause & exit /b 1
)
echo [6/6] Собираю установщик...
"%ISCC%" /DAppVersion=%VER% installer.iss || (pause & exit /b 1)
echo.
echo ГОТОВО. Версия %VER%
echo Установщик: installer_out\RustDropsFarmer_Setup_%VER%.exe
echo.
echo ВАЖНО: сначала закройте старую программу ^(значок в трее -^> Выход^), затем запустите этот установщик.
echo После запуска версия видна в заголовке окна: v%VER%
start "" explorer "installer_out"
pause
