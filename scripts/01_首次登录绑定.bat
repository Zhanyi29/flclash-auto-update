@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0.."
python -m flclash_auto_update --setup-login --verbose
set "EXIT_CODE=%ERRORLEVEL%"
popd
echo.
if not "%EXIT_CODE%"=="0" (
    echo [错误] 登录绑定失败，退出码: %EXIT_CODE%
)
pause
exit /b %EXIT_CODE%
