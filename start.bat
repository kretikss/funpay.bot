@echo off
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
  echo Python not found.
  echo Install it from python.org and tick "Add python.exe to PATH".
  pause
  exit /b
)

python -c "import FunPayAPI" >nul 2>&1
if errorlevel 1 (
  echo Installing FunPayAPI, one moment...
  python -m pip install -r requirements.txt
)

python funpay_bot.py
pause
