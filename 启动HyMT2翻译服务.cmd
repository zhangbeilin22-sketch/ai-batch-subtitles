@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Hy-MT2-1.8B Q8_0 Translation Service (8086)
echo ============================================================
echo   Hy-MT2-1.8B Q8_0 本地翻译服务
echo   API: http://127.0.0.1:8086/v1
echo   模型目录: 模型\Hy-MT2-1.8B-GGUF
echo   日志文件: 日志\hy-mt2-8086.log
echo ============================================================
echo.
py -3.14 "%~dp0app.py" --start-translator
echo.
if errorlevel 1 (
    echo 启动失败，请查看上面的错误信息和日志。
) else (
    echo 服务已在后台运行，本窗口可以关闭。
)
echo.
pause
