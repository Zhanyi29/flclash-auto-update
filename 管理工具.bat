@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
title FlClash 自动更新管理工具
pushd "%~dp0"
set "EOF_COUNT=0"

:MENU
cls
echo ============================================================
echo              FlClash 自动更新管理工具
echo ============================================================
echo.
echo   [1] 首次登录绑定 (--setup-login --verbose)
echo   [2] 立即强制更新一次 (--force --verbose)
echo   [3] 检测当前代理健康状态 (--check-only --verbose)
echo   [4] 创建桌面快捷方式 “FlClash (自动更新)” (--create-shortcut --verbose)
echo   [5] 安装“打开 FlClash 自动监听”任务 (--install-watcher --verbose)
echo   [6] 卸载“打开 FlClash 自动监听”任务 (--uninstall-watcher --verbose)
echo   [7] 安装“开机 + 每日定时检测”任务 (--install-task --verbose)
echo   [8] 卸载“开机 + 每日定时检测”任务 (--uninstall-task --verbose)
echo   [9] iPhone 小火箭一键导入（局域网扫码直导 3.1 ^& 3.2）(--ios-import --verbose)
echo   [10] 同步登录 Cookie 到轻量云中转服务 (--sync-relay-cookie --verbose)
echo   [0] 退出
echo.
echo ============================================================
:PROMPT
set "CHOICE="
set /p "CHOICE=请输入选项编号 [0-10]: "
if not defined CHOICE (
    timeout /t 0 >nul 2>&1
    if errorlevel 1 (
        set /a EOF_COUNT+=1
        if !EOF_COUNT! geq 3 goto EXIT
        goto PROMPT
    )
    set "EOF_COUNT=0"
    goto MENU
)
set "EOF_COUNT=0"

:TRIM_LEFT
if defined CHOICE (
    if "!CHOICE:~0,1!"==" " (
        set "CHOICE=!CHOICE:~1!"
        goto TRIM_LEFT
    )
    if "!CHOICE:~0,1!"=="	" (
        set "CHOICE=!CHOICE:~1!"
        goto TRIM_LEFT
    )
)
:TRIM_RIGHT
if defined CHOICE (
    if "!CHOICE:~-1!"==" " (
        set "CHOICE=!CHOICE:~0,-1!"
        goto TRIM_RIGHT
    )
    if "!CHOICE:~-1!"=="	" (
        set "CHOICE=!CHOICE:~0,-1!"
        goto TRIM_RIGHT
    )
)
if not defined CHOICE goto MENU

if "!CHOICE!"=="0" goto EXIT
if "!CHOICE!"=="1" (
    set "ARGS=--setup-login --verbose"
    set "TASK_NAME=首次登录绑定"
    goto RUN
)
if "!CHOICE!"=="2" (
    set "ARGS=--force --verbose"
    set "TASK_NAME=立即强制更新一次"
    goto RUN
)
if "!CHOICE!"=="3" (
    set "ARGS=--check-only --verbose"
    set "TASK_NAME=检测当前代理健康状态"
    goto RUN
)
if "!CHOICE!"=="4" (
    set "ARGS=--create-shortcut --verbose"
    set "TASK_NAME=创建桌面快捷方式"
    goto RUN
)
if "!CHOICE!"=="5" (
    set "ARGS=--install-watcher --verbose"
    set "TASK_NAME=安装打开 FlClash 自动监听任务"
    goto RUN
)
if "!CHOICE!"=="6" (
    set "ARGS=--uninstall-watcher --verbose"
    set "TASK_NAME=卸载打开 FlClash 自动监听任务"
    goto RUN
)
if "!CHOICE!"=="7" (
    set "ARGS=--install-task --verbose"
    set "TASK_NAME=安装开机 + 每日定时检测任务"
    goto RUN
)
if "!CHOICE!"=="8" (
    set "ARGS=--uninstall-task --verbose"
    set "TASK_NAME=卸载开机 + 每日定时检测任务"
    goto RUN
)
if "!CHOICE!"=="9" (
    set "ARGS=--ios-import --verbose"
    set "TASK_NAME=iPhone 小火箭局域网扫码一键导入"
    goto RUN
)
if "!CHOICE!"=="10" (
    set "ARGS=--sync-relay-cookie --verbose"
    set "TASK_NAME=同步登录 Cookie 到轻量云中转服务"
    goto RUN
)

echo.
echo [提示] 无效选项: !CHOICE! ，请输入 0 到 10 之间的数字。
timeout /t 2 >nul 2>&1
goto MENU

:RUN
echo.
echo ============================================================
echo 正在执行: %TASK_NAME%
echo 命令: python -m flclash_auto_update %ARGS%
echo ============================================================
echo.
python -m flclash_auto_update %ARGS%
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not "%EXIT_CODE%"=="0" (
    echo [错误] %TASK_NAME% 失败，退出码: %EXIT_CODE%
) else (
    echo [完成] %TASK_NAME% 执行成功。
)
echo.
pause
goto MENU

:EXIT
popd
exit /b 0
