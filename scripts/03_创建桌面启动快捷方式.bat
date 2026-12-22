@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0.."
python -m flclash_auto_update --create-shortcut --verbose
set "EXIT_CODE=%ERRORLEVEL%"
popd
echo.
if not "%EXIT_CODE%"=="0" (
    echo [错误] 创建桌面启动快捷方式失败，退出码: %EXIT_CODE%
)
pause
exit /b %EXIT_CODE%
