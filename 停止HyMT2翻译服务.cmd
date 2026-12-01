@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在停止 Hy-MT2 8086 翻译服务...
py -3.14 "%~dp0app.py" --stop-translator
echo.
pause