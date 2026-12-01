@echo off
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
py -3.14 scripts\setup_windows.py %*
set "setup_exit=%errorlevel%"
popd
if not "%setup_exit%"=="0" echo 安装未完成，请查看以上输出，解决后重新运行此脚本。
pause
exit /b %setup_exit%
