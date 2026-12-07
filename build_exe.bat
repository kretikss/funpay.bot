@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --onefile --name funpay_bot funpay_bot.py
echo.
echo Done. Your program: dist\funpay_bot.exe
pause
