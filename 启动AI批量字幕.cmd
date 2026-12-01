@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   AI 批量字幕 - 诊断启动
echo ============================================
echo.
py -3.14 app.py %*
if errorlevel 1 (
    echo.
    echo 程序退出，错误码 %errorlevel%。
    pause
)
