@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul || (
  echo Python не найден. Установите Python 3.9+ с python.org и отметьте "Add python.exe to PATH".
  pause
  exit /b 1
)

echo [1/2] Устанавливаю зависимости...
python -m pip install --upgrade -r requirements.txt pyinstaller || goto :error

echo [2/2] Собираю AutoClicker.exe...
python -m PyInstaller --noconfirm --clean --onefile --noconsole ^
  --name AutoClicker ^
  --icon assets\logo.ico ^
  --add-data "assets;assets" ^
  --hidden-import pystray._win32 ^
  --hidden-import pynput.keyboard._win32 ^
  --hidden-import pynput.mouse._win32 ^
  autoclicker.py || goto :error

echo.
echo Готово: %~dp0dist\AutoClicker.exe
explorer dist
pause
exit /b 0

:error
echo.
echo Ошибка сборки — пролистайте вывод выше.
pause
exit /b 1
