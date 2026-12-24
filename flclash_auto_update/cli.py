"""Command-line entry point for FlClash Auto-Update."""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .browser_auth import (
    extract_subscription_url_via_browser,
    setup_login_session,
)
from .config import (
    AppConfig,
    load_config,
    load_state,
    read_current_profile_url,
    read_flclash_auto_run,
    redact_url,
    save_state,
)
from .fetcher import FetchResult, fetch_and_validate_profile
from .ios_server import serve_ios_import_page
from .relay_sync import (
    extract_cookies_from_browser_profile,
    get_cookie_hours_remaining,
    push_cookies_to_relay,
    sync_relay_cookie,
)
from .flclash_ctl import (
    SingleInstanceLock,
    atomic_write_profile,
    backup_database,
    backup_profile,
    check_proxy_health,
    create_desktop_launcher_shortcut,
    disable_system_proxy,
    get_flclash_pids,
    get_system_proxy_enabled,
    is_flclash_running,
    launch_flclash_only,
    rollback_profile,
    set_profile_selected_node,
    start_flclash,
    stop_flclash,
)
from .notifier import notify, setup_logging

TASK_LOGON_NAME = "FlClashAutoUpdate_Logon"
TASK_DAILY_NAME = "FlClashAutoUpdate_Daily"
TASK_WATCHER_NAME = "FlClashAutoUpdate_Watcher"
SELF_RESTART_SUPPRESS_SECONDS = 60.0
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _profile_path(cfg: AppConfig) -> Path:
    if not cfg.profile_id:
        raise RuntimeError(
            "FlClash profile_id could not be auto-discovered. "
            "Import a profile in FlClash first or set 'profile_id' in config.json."
        )
    return cfg.flclash_data_dir / "profiles" / f"{cfg.profile_id}.yaml"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_within_cooldown(state: dict[str, Any], cooldown_minutes: int) -> bool:
    if cooldown_minutes <= 0:
        return False
    dt = _parse_iso_timestamp(state.get("last_updated_at"))
    if dt is None:
        return False
    elapsed = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
    return 0.0 <= elapsed < cooldown_minutes * 60.0


def _is_new_local_day(state: dict[str, Any]) -> bool:
    dt = _parse_iso_timestamp(state.get("last_updated_at"))
    if dt is None:
        return True
    return dt.astimezone().date() != datetime.now().astimezone().date()


def _is_within_self_restart_window(
    state: dict[str, Any], window_seconds: float = SELF_RESTART_SUPPRESS_SECONDS
) -> bool:
    raw_ts = state.get("last_self_restart_ts")
    if raw_ts is None:
        return False
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return False
    elapsed = time.time() - ts
    return 0.0 <= elapsed < window_seconds


def _stamp_self_restart(state_dir: Path) -> None:
    state = load_state(state_dir)
    state["last_self_restart_ts"] = time.time()
    save_state(state_dir, state)


def _warn_if_auto_run_disabled(
    cfg: AppConfig, logger: logging.Logger, print_output: bool = False
) -> bool | None:
    auto_run = read_flclash_auto_run(cfg.flclash_data_dir)
    if auto_run is False:
        msg = (
            "检测到 FlClash 未开启「工具 → 应用程序 → 自动运行」，"
            "自动重启后代理可能不会自动开启。"
        )
        logger.warning(
            "FlClash appSettingProps.autoRun is false; remind user to enable "
            "「工具 → 应用程序 → 自动运行」 so restarts activate the proxy automatically."
        )
        if print_output:
            print(f"[WARN] {msg}")
    return auto_run


def _is_example_tutorial_url(url: str) -> bool:
    if not url:
        return True
    lower = url.lower()
    return "your-provider.example.com" in lower or "example.com/" in lower


def _resolve_pythonw() -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def _write_entry_script(
    cfg: AppConfig,
    config_path: Path | None,
    filename: str,
    extra_args: list[str],
) -> Path:
    """Create a tiny launcher script so scheduled/shortcut entries work from any cwd."""
    repo_root = Path(__file__).resolve().parent.parent
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    entry_path = cfg.state_dir / filename
    cli_args = list(extra_args)
    if config_path:
        cli_args.extend(["--config", str(config_path)])
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from flclash_auto_update.cli import main\n"
        f"raise SystemExit(main({cli_args!r}))\n"
    )
    entry_path.write_text(script, encoding="utf-8")
    return entry_path


def _write_scheduled_entry_script(cfg: AppConfig, config_path: Path | None) -> Path:
    """Create a tiny launcher script so scheduled tasks work from any cwd."""
    return _write_entry_script(cfg, config_path, "scheduled_entry.py", [])


def _run_schtasks(args: list[str], logger: logging.Logger) -> subprocess.CompletedProcess[str]:
    logger.debug("Executing: schtasks.exe %s", " ".join(args))
    return subprocess.run(
        ["schtasks.exe", *args],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def install_tasks(
    cfg: AppConfig,
    config_path: Path | None,
    logger: logging.Logger,
) -> int:
    """Register logon (+45s delay) and daily Windows Task Scheduler tasks."""
    if not _TIME_RE.match(cfg.daily_schedule_time):
        logger.error(
            "Invalid daily_schedule_time '%s'. Expected HH:MM (24-hour format).",
            cfg.daily_schedule_time,
        )
        return 1

    pythonw = _resolve_pythonw()
    entry_script = _write_scheduled_entry_script(cfg, config_path)
    task_cmd = f'"{pythonw}" "{entry_script}"'

    jobs = [
        (
            TASK_LOGON_NAME,
            [
                "/Create",
                "/F",
                "/TN",
                TASK_LOGON_NAME,
                "/SC",
                "ONLOGON",
                "/DELAY",
                "0000:45",
                "/TR",
                task_cmd,
            ],
        ),
        (
            TASK_DAILY_NAME,
            [
                "/Create",
                "/F",
                "/TN",
                TASK_DAILY_NAME,
                "/SC",
                "DAILY",
                "/ST",
                cfg.daily_schedule_time,
                "/TR",
                task_cmd,
            ],
        ),
    ]

    ok = True
    for name, args in jobs:
        proc = _run_schtasks(args, logger)
        if proc.returncode == 0:
            logger.info("Installed scheduled task: %s", name)
            print(f"[OK] 已安装定时任务: {name}")
        else:
            ok = False
            detail = (proc.stderr or proc.stdout).strip()
            logger.error("Failed to install task %s: %s", name, detail)
            print(f"[ERROR] 安装定时任务失败 ({name}): {detail}")

    return 0 if ok else 1


def uninstall_tasks(logger: logging.Logger) -> int:
    """Remove both scheduled tasks cleanly."""
    ok = True
    for name in (TASK_LOGON_NAME, TASK_DAILY_NAME):
        proc = _run_schtasks(["/Delete", "/TN", name, "/F"], logger)
        if proc.returncode == 0:
            logger.info("Deleted scheduled task: %s", name)
            print(f"[OK] 已卸载定时任务: {name}")
        else:
            detail = (proc.stderr or proc.stdout).strip()
            # Treat already-missing task as non-fatal
            if "cannot find" in detail.lower() or "找不到" in detail:
                logger.info("Scheduled task not present (skipping): %s", name)
                print(f"[SKIP] 定时任务不存在: {name}")
            else:
                ok = False
                logger.error("Failed to delete task %s: %s", name, detail)
                print(f"[ERROR] 卸载定时任务失败 ({name}): {detail}")
    return 0 if ok else 1


def install_watcher(
    cfg: AppConfig,
    config_path: Path | None,
    logger: logging.Logger,
) -> int:
    """Register a logon Task Scheduler entry running the lightweight process watcher."""
    pythonw = _resolve_pythonw()
    entry_script = _write_entry_script(cfg, config_path, "watcher_entry.py", ["--watch"])
    task_cmd = f'"{pythonw}" "{entry_script}"'
    args = [
        "/Create",
        "/F",
        "/TN",
        TASK_WATCHER_NAME,
        "/SC",
        "ONLOGON",
        "/DELAY",
        "0000:15",
        "/TR",
        task_cmd,
    ]
    proc = _run_schtasks(args, logger)
    if proc.returncode == 0:
        logger.info("Installed watcher scheduled task: %s", TASK_WATCHER_NAME)
        print(f"[OK] 已安装启动监听任务: {TASK_WATCHER_NAME}")
        return 0
    detail = (proc.stderr or proc.stdout).strip()
    logger.error("Failed to install watcher task %s: %s", TASK_WATCHER_NAME, detail)
    print(f"[ERROR] 安装启动监听任务失败 ({TASK_WATCHER_NAME}): {detail}")
    return 1


def uninstall_watcher(logger: logging.Logger) -> int:
    """Remove the watcher scheduled task cleanly."""
    proc = _run_schtasks(["/Delete", "/TN", TASK_WATCHER_NAME, "/F"], logger)
    if proc.returncode == 0:
        logger.info("Deleted watcher scheduled task: %s", TASK_WATCHER_NAME)
        print(f"[OK] 已卸载启动监听任务: {TASK_WATCHER_NAME}")
        return 0
    detail = (proc.stderr or proc.stdout).strip()
    if "cannot find" in detail.lower() or "找不到" in detail:
        logger.info("Watcher scheduled task not present (skipping): %s", TASK_WATCHER_NAME)
        print(f"[SKIP] 启动监听任务不存在: {TASK_WATCHER_NAME}")
        return 0
    logger.error("Failed to delete watcher task %s: %s", TASK_WATCHER_NAME, detail)
    print(f"[ERROR] 卸载启动监听任务失败 ({TASK_WATCHER_NAME}): {detail}")
    return 1


def run_create_shortcut(
    cfg: AppConfig,
    config_path: Path | None,
    logger: logging.Logger,
) -> int:
    """Create a Desktop shortcut with FlClash's real icon that triggers --launch."""
    repo_root = Path(__file__).resolve().parent.parent
    entry_script = _write_entry_script(cfg, config_path, "launch_entry.py", ["--launch"])
    if not cfg.flclash_exe.is_file():
        logger.warning("FlClash executable not found at %s; shortcut icon may be blank.", cfg.flclash_exe)
    shortcut_path = create_desktop_launcher_shortcut(
        repo_root,
        cfg.flclash_exe,
        entry_script=entry_script,
    )
    print(f"[OK] 已创建桌面启动快捷方式: {shortcut_path}")
    return 0


def _maybe_auto_sync_relay_cookie(cfg: AppConfig, logger: logging.Logger) -> None:
    """Best-effort headless cookie sync to the configured cloud relay (never raises)."""
    if not cfg.relay_url.strip() or not cfg.relay_secret_token.strip():
        return
    if not cfg.tutorial_url.strip():
        return
    try:
        cookies = extract_cookies_from_browser_profile(
            cfg.tutorial_url,
            cfg.browser_profile_dir,
            browser_channel=cfg.browser_channel,
        )
        if not cookies:
            return
        hours = get_cookie_hours_remaining(cookies)
        if hours is not None and hours <= 0:
            logger.debug("Skipping auto relay cookie sync: local cookies already expired.")
            return
        status = push_cookies_to_relay(
            cfg.relay_url,
            cfg.relay_secret_token,
            cookies,
            timeout=10.0,
        )
        if status.get("verify_error"):
            logger.warning("Auto relay cookie sync verify warning: %s", status["verify_error"])
        else:
            logger.info(
                "Auto-synced %d cookie(s) to relay (hours_remaining=%s).",
                len(cookies),
                status.get("cookie_hours_remaining"),
            )
    except Exception as exc:
        logger.warning("Auto relay cookie sync skipped (non-fatal): %s", exc)


def run_launch(cfg: AppConfig, logger: logging.Logger) -> int:
    """Mode A launcher: update (if needed/outside cooldown) then launch FlClash; offline-safe."""
    _warn_if_auto_run_disabled(cfg, logger)
    if is_flclash_running():
        healthy = check_proxy_health(
            mixed_port=cfg.mixed_port,
            url=cfg.health_check_url,
            timeout=cfg.health_check_timeout,
            retries=cfg.health_check_retries,
        )
        if healthy:
            logger.info("FlClash is already running and healthy; focusing existing window.")
            launch_flclash_only(cfg.flclash_exe)
            return 0
        logger.warning("FlClash is already running but proxy is unhealthy; running recovery update.")
        return run_update(cfg, force=True, logger=logger)

    try:
        profile_path = _profile_path(cfg)
    except RuntimeError as exc:
        logger.error("Launch update skipped (profile unresolved): %s", exc)
        notify("FlClash 更新跳过", str(exc))
        _stamp_self_restart(cfg.state_dir)
        return 0 if launch_flclash_only(cfg.flclash_exe) is not None else 1

    state = load_state(cfg.state_dir)
    if profile_path.is_file() and _is_within_cooldown(state, cfg.launch_cooldown_minutes):
        logger.info(
            "Launch cooldown active (%d min); launching FlClash directly.",
            cfg.launch_cooldown_minutes,
        )
        _stamp_self_restart(cfg.state_dir)
        return 0 if launch_flclash_only(cfg.flclash_exe) is not None else 1

    try:
        lock = SingleInstanceLock(cfg.lock_path)
        lock.__enter__()
    except RuntimeError as exc:
        logger.info("Another updater instance is already running (%s); launching FlClash directly.", exc)
        _stamp_self_restart(cfg.state_dir)
        return 0 if launch_flclash_only(cfg.flclash_exe) is not None else 1
    except Exception as exc:
        logger.warning("Failed to acquire launch lock: %s; launching FlClash directly.", exc)
        _stamp_self_restart(cfg.state_dir)
        return 0 if launch_flclash_only(cfg.flclash_exe) is not None else 1

    pid: int | None = None
    try:
        try:
            disable_system_proxy()
            state = load_state(cfg.state_dir)
            tier1_url = state.get("last_url") or read_current_profile_url(
                cfg.flclash_data_dir, cfg.profile_id
            )

            chosen_url: str | None = None
            chosen_result: FetchResult | None = None

            # Tier 1: Fast direct fetch; if valid YAML is returned, use it directly without browser.
            if tier1_url:
                logger.info("Launch Tier 1: Trying last known URL %s", redact_url(tier1_url))
                try:
                    res = _fetch_profile(cfg, tier1_url)
                    chosen_url = tier1_url
                    chosen_result = res
                    logger.info(
                        "Launch Tier 1 succeeded (%d proxies, sha256=%s).",
                        res.proxy_count,
                        res.sha256[:12],
                    )
                except Exception as exc:
                    logger.warning("Launch Tier 1 failed: %s", exc)
            else:
                logger.info("Launch Tier 1 skipped: no cached or FlClash database subscription URL found.")

            # Tier 2: Isolated browser fallback only if Tier 1 failed or URL is unavailable.
            if chosen_result is None and not _is_example_tutorial_url(cfg.tutorial_url):
                logger.info("Launch Tier 2: Extracting subscription URL via browser fallback.")
                try:
                    tier2_url = extract_subscription_url_via_browser(
                        tutorial_url=cfg.tutorial_url,
                        profile_dir=cfg.browser_profile_dir,
                        browser_channel=cfg.browser_channel,
                        login_wait_seconds=cfg.login_wait_seconds,
                    )
                    res = _fetch_profile(cfg, tier2_url)
                    chosen_url = tier2_url
                    chosen_result = res
                    logger.info(
                        "Launch Tier 2 succeeded (%d proxies, sha256=%s).",
                        res.proxy_count,
                        res.sha256[:12],
                    )
                except Exception as exc:
                    logger.error("Launch Tier 2 failed: %s", exc)

            if chosen_result is not None and chosen_url is not None:
                backup_path = backup_profile(profile_path, cfg.backup_dir, keep=cfg.backup_keep)
                atomic_write_profile(profile_path, chosen_result.raw_bytes)
                logger.info(
                    "Launch wrote profile atomically (%d bytes, backup=%s).",
                    len(chosen_result.raw_bytes),
                    backup_path.name if backup_path else "none",
                )
                _apply_selected_node(cfg, chosen_result, logger)
                state["last_url"] = chosen_url
                state["last_sha256"] = chosen_result.sha256
                state["last_updated_at"] = _utc_now_iso()
                state["last_proxy_count"] = chosen_result.proxy_count
                state["last_self_restart_ts"] = time.time()
                save_state(cfg.state_dir, state)
                _maybe_auto_sync_relay_cookie(cfg, logger)
                notify(
                    "FlClash 启动前已更新",
                    f"共 {chosen_result.proxy_count} 个节点，正在启动 FlClash。",
                )
            else:
                logger.warning("Launch update failed; starting FlClash anyway (offline safety).")
                notify(
                    "FlClash 更新失败（离线保护）",
                    "未能获取最新订阅，仍将使用现有配置启动 FlClash。",
                )
                _stamp_self_restart(cfg.state_dir)
        except Exception as exc:
            logger.exception("Unexpected error during launch update: %s; still launching FlClash.", exc)
            notify(
                "FlClash 更新异常（离线保护）",
                "启动前检查发生异常，仍将直接启动 FlClash。",
            )
            _stamp_self_restart(cfg.state_dir)

        pid = launch_flclash_only(cfg.flclash_exe)
        _stamp_self_restart(cfg.state_dir)
    finally:
        lock.__exit__(None, None, None)

    return 0 if pid is not None else 1


def run_watch(
    cfg: AppConfig,
    logger: logging.Logger,
    max_iterations: int | None = None,
) -> int:
    """Mode B lightweight background watcher: detect fresh FlClash launches and auto-update."""
    lock_path = cfg.state_dir / "watcher.lock"
    try:
        lock = SingleInstanceLock(lock_path)
        lock.__enter__()
    except RuntimeError as exc:
        logger.info("Another watcher instance is already running (%s); exiting.", exc)
        return 0
    except Exception as exc:
        logger.error("Failed to acquire watcher lock: %s", exc)
        return 1

    logger.info(
        "Watcher started (poll=%.1fs, grace=%.1fs, new_day=%s).",
        cfg.watch_poll_seconds,
        cfg.watch_startup_grace_seconds,
        cfg.watch_update_on_new_day,
    )
    try:
        prev_pids = get_flclash_pids()
        if prev_pids:
            logger.info("FlClash is already running at watcher startup (pids=%s); ignoring.", sorted(prev_pids))

        iteration = 0
        while max_iterations is None or iteration < max_iterations:
            iteration += 1
            curr_pids = get_flclash_pids()
            if not prev_pids and curr_pids:
                state = load_state(cfg.state_dir)
                if _is_within_self_restart_window(state, SELF_RESTART_SUPPRESS_SECONDS):
                    logger.info(
                        "Ignoring FlClash start (pids=%s): within %.0fs self-restart suppression window.",
                        sorted(curr_pids),
                        SELF_RESTART_SUPPRESS_SECONDS,
                    )
                else:
                    logger.info(
                        "Detected fresh FlClash launch (pids=%s); waiting %.1fs grace period.",
                        sorted(curr_pids),
                        cfg.watch_startup_grace_seconds,
                    )
                    if cfg.watch_startup_grace_seconds > 0:
                        time.sleep(cfg.watch_startup_grace_seconds)

                    after_pids = get_flclash_pids()
                    if not after_pids:
                        logger.info("FlClash closed during startup grace period; skipping.")
                    else:
                        state = load_state(cfg.state_dir)
                        if _is_within_self_restart_window(state, SELF_RESTART_SUPPRESS_SECONDS):
                            logger.info(
                                "Ignoring FlClash launch after grace period: within self-restart suppression window."
                            )
                        else:
                            need_new_day = cfg.watch_update_on_new_day and _is_new_local_day(state)
                            if need_new_day:
                                logger.info(
                                    "New calendar day since last update; triggering update on FlClash launch."
                                )
                                run_update(cfg, force=True, logger=logger)
                            elif not check_proxy_health(
                                mixed_port=cfg.mixed_port,
                                url=cfg.health_check_url,
                                timeout=cfg.health_check_timeout,
                                retries=cfg.health_check_retries,
                            ):
                                logger.warning(
                                    "Proxy health check failed after FlClash launch; triggering recovery update."
                                )
                                run_update(cfg, force=True, logger=logger)
                            else:
                                logger.info("FlClash launched and proxy is healthy; no update needed.")
                    curr_pids = get_flclash_pids()

            prev_pids = curr_pids
            if max_iterations is not None and iteration >= max_iterations:
                break
            time.sleep(cfg.watch_poll_seconds)
    except KeyboardInterrupt:
        logger.info("Watcher stopped by keyboard interrupt.")
    finally:
        lock.__exit__(None, None, None)
    return 0


def run_check_only(cfg: AppConfig, logger: logging.Logger) -> int:
    """Check FlClash status, system proxy, and proxy health without making changes."""
    running = is_flclash_running()
    sys_proxy = get_system_proxy_enabled()
    print(f"FlClash running : {running}")
    print(f"System proxy on : {sys_proxy}")
    print(f"Mixed port      : {cfg.mixed_port}")
    _warn_if_auto_run_disabled(cfg, logger, print_output=True)

    if not running:
        print("Proxy health    : skipped (FlClash not running)")
        logger.info("Check-only: FlClash is not running.")
        return 1

    healthy = check_proxy_health(
        mixed_port=cfg.mixed_port,
        url=cfg.health_check_url,
        timeout=cfg.health_check_timeout,
        retries=cfg.health_check_retries,
    )
    print(f"Proxy health    : {'OK' if healthy else 'FAILED'}")
    logger.info("Check-only result: healthy=%s", healthy)
    return 0 if healthy else 1


def run_setup_login(cfg: AppConfig, logger: logging.Logger) -> int:
    """Guide the user through one-time browser login and save the extracted URL."""
    if _is_example_tutorial_url(cfg.tutorial_url):
        logger.error(
            "Please configure a real 'tutorial_url' in config.json before running --setup-login."
        )
        print("[ERROR] 请先在 config.json 中填写真实的 tutorial_url。")
        return 1

    # If FlClash is running with an unhealthy proxy, stop it so system proxy is cleared.
    if is_flclash_running():
        healthy = check_proxy_health(
            mixed_port=cfg.mixed_port,
            url=cfg.health_check_url,
            timeout=cfg.health_check_timeout,
            retries=1,
        )
        if not healthy:
            logger.info(
                "FlClash proxy appears unhealthy; stopping FlClash and clearing system proxy before login."
            )
            stop_flclash()
        else:
            logger.info(
                "FlClash is running (healthy). Browser will connect directly via --no-proxy-server."
            )

    sub_url = setup_login_session(
        tutorial_url=cfg.tutorial_url,
        profile_dir=cfg.browser_profile_dir,
        browser_channel=cfg.browser_channel,
        wait_seconds=max(cfg.login_wait_seconds, 300),
    )
    if not sub_url:
        print("[ERROR] 未能提取到订阅链接，请重试或检查是否已完成登录并打开 FlClash 教程页。")
        return 1

    state = load_state(cfg.state_dir)
    state["last_url"] = sub_url
    state["login_bound_at"] = _utc_now_iso()
    save_state(cfg.state_dir, state)

    redacted = redact_url(sub_url)
    logger.info("Saved initial subscription URL to state.json: %s", redacted)
    print(f"[OK] 登录会话已保存，提取到订阅链接: {redacted}")
    _maybe_auto_sync_relay_cookie(cfg, logger)
    notify("FlClash 登录绑定成功", "已保存登录会话与订阅链接，后续可自动更新。")
    return 0


def run_update(cfg: AppConfig, force: bool, logger: logging.Logger) -> int:
    """Execute the two-tier deadlock-safe FlClash profile update workflow."""
    try:
        lock = SingleInstanceLock(cfg.lock_path)
    except Exception as exc:
        logger.warning("Failed to initialize lock: %s", exc)
        return 1

    try:
        lock.__enter__()
    except RuntimeError as exc:
        logger.info("Another updater instance is already running (%s); skipping.", exc)
        return 0

    try:
        return _run_update_locked(cfg, force=force, logger=logger)
    except RuntimeError as exc:
        logger.error("Update aborted: %s", exc)
        return 1
    finally:
        lock.__exit__(None, None, None)


def _fetch_profile(cfg: AppConfig, url: str) -> FetchResult:
    return fetch_and_validate_profile(
        url=url,
        user_agent=cfg.user_agent,
        timeout=20.0,
        allow_insecure_ip_tls=cfg.allow_insecure_ip_tls,
        preferred_group=cfg.preferred_group,
        preferred_node_patterns=cfg.preferred_node_patterns,
        reorder_preferred_nodes=cfg.reorder_preferred_nodes,
        auto_select_node_patterns=cfg.auto_select_node_patterns,
    )


def _apply_selected_node(
    cfg: AppConfig, result: FetchResult, logger: logging.Logger
) -> tuple[Path | None, str | None]:
    """Back up database.sqlite and update selected_map while FlClash is stopped."""
    if not (cfg.auto_select_preferred_node and cfg.preferred_group and result.selected_node):
        return None, None
    db_backup = backup_database(
        cfg.flclash_data_dir, cfg.backup_dir, keep=cfg.backup_keep
    )
    if set_profile_selected_node(
        cfg.flclash_data_dir,
        cfg.profile_id,
        cfg.preferred_group,
        result.selected_node,
    ):
        logger.info(
            "Selected node for group '%s': %s",
            cfg.preferred_group,
            result.selected_node,
        )
        return db_backup, result.selected_node
    return db_backup, None


def _run_update_locked(cfg: AppConfig, force: bool, logger: logging.Logger) -> int:
    _warn_if_auto_run_disabled(cfg, logger)
    # Step 1: Health-check gate (skipped on --force)
    if not force:
        if not is_flclash_running():
            logger.info("FlClash is not running; skipping scheduled update.")
            return 0
        if check_proxy_health(
            mixed_port=cfg.mixed_port,
            url=cfg.health_check_url,
            timeout=cfg.health_check_timeout,
            retries=cfg.health_check_retries,
        ):
            logger.info("Proxy health check passed; no update needed.")
            return 0
        logger.warning("Proxy health check failed after retries; starting recovery update.")

    # Step 2: Locate local profile and compute baseline hash
    profile_path = _profile_path(cfg)
    existing_sha256 = _file_sha256(profile_path)
    logger.info(
        "Target profile: %s (existing sha256=%s)",
        profile_path,
        existing_sha256[:12] if existing_sha256 else "none",
    )

    # Step 3: Stop FlClash and clear system proxy to eliminate dead-proxy deadlock
    stop_flclash()

    state = load_state(cfg.state_dir)
    tier1_url = state.get("last_url") or read_current_profile_url(
        cfg.flclash_data_dir, cfg.profile_id
    )

    chosen_url: str | None = None
    chosen_result: FetchResult | None = None
    tier1_fallback_result: FetchResult | None = None

    # Step 4: Tier 1 (Fast Path) — direct HTTP download of last known URL
    if tier1_url:
        logger.info("Tier 1: Trying last known URL %s", redact_url(tier1_url))
        try:
            res = _fetch_profile(cfg, tier1_url)
            if existing_sha256 is None or res.sha256 != existing_sha256:
                chosen_url = tier1_url
                chosen_result = res
                logger.info(
                    "Tier 1 succeeded with updated profile (%d proxies, sha256=%s).",
                    res.proxy_count,
                    res.sha256[:12],
                )
            else:
                tier1_fallback_result = res
                logger.info(
                    "Tier 1 returned identical content to existing profile (sha256=%s); "
                    "checking Tier 2 for a rotated subscription URL.",
                    res.sha256[:12],
                )
        except Exception as exc:
            logger.warning("Tier 1 failed: %s", exc)
    else:
        logger.info("Tier 1 skipped: no cached or FlClash database subscription URL found.")

    # Step 5: Tier 2 (Browser Fallback) — isolated Playwright profile
    if chosen_result is None and not _is_example_tutorial_url(cfg.tutorial_url):
        logger.info("Tier 2: Extracting subscription URL via browser fallback.")
        try:
            tier2_url = extract_subscription_url_via_browser(
                tutorial_url=cfg.tutorial_url,
                profile_dir=cfg.browser_profile_dir,
                browser_channel=cfg.browser_channel,
                login_wait_seconds=cfg.login_wait_seconds,
            )
            res = _fetch_profile(cfg, tier2_url)
            chosen_url = tier2_url
            chosen_result = res
            logger.info(
                "Tier 2 succeeded (%d proxies, sha256=%s).",
                res.proxy_count,
                res.sha256[:12],
            )
        except Exception as exc:
            logger.error("Tier 2 failed: %s", exc)

    # On manual --force, allow re-applying a valid identical Tier 1 profile if Tier 2 had nothing newer
    if chosen_result is None and force and tier1_fallback_result is not None:
        logger.info("Force mode: remote profile is unchanged; re-applying validated Tier 1 profile.")
        chosen_url = tier1_url
        chosen_result = tier1_fallback_result

    if chosen_result is None or chosen_url is None:
        msg = "无法获取有效订阅配置，已保持系统代理关闭以免断网。"
        logger.error("Update failed: no valid profile fetched from Tier 1 or Tier 2.")
        notify("FlClash 更新失败", msg)
        return 1

    # Step 6: Backup & atomic write
    backup_path = backup_profile(profile_path, cfg.backup_dir, keep=cfg.backup_keep)
    atomic_write_profile(profile_path, chosen_result.raw_bytes)
    logger.info(
        "Wrote profile atomically (%d bytes, backup=%s).",
        len(chosen_result.raw_bytes),
        backup_path.name if backup_path else "none",
    )
    db_backup, selected_node_applied = _apply_selected_node(cfg, chosen_result, logger)

    # Step 7: Restart FlClash & verify proxy health
    _stamp_self_restart(cfg.state_dir)
    started = start_flclash(cfg.flclash_exe, cfg.mixed_port, wait_timeout=15.0)
    _stamp_self_restart(cfg.state_dir)
    healthy = started and check_proxy_health(
        mixed_port=cfg.mixed_port,
        url=cfg.health_check_url,
        timeout=cfg.health_check_timeout,
        retries=cfg.health_check_retries,
    )

    if not healthy:
        logger.error("Post-restart health check failed (started=%s).", started)
        if backup_path is not None:
            logger.warning("Rolling back profile from backup: %s", backup_path)
            _stamp_self_restart(cfg.state_dir)
            rolled_back = rollback_profile(
                profile_path,
                backup_path,
                cfg.flclash_exe,
                cfg.mixed_port,
                db_backup_path=db_backup,
                data_dir=cfg.flclash_data_dir,
            )
            _stamp_self_restart(cfg.state_dir)
            logger.info("Rollback completed (restarted=%s).", rolled_back)
        notify(
            "FlClash 更新回滚",
            "新订阅重启后健康检查失败，已自动回滚到上一份备份。",
        )
        return 1

    # Step 8: Persist state and notify
    state["last_url"] = chosen_url
    state["last_sha256"] = chosen_result.sha256
    state["last_updated_at"] = _utc_now_iso()
    state["last_proxy_count"] = chosen_result.proxy_count
    state["last_self_restart_ts"] = time.time()
    save_state(cfg.state_dir, state)
    _maybe_auto_sync_relay_cookie(cfg, logger)

    pref_note = ""
    if chosen_result.matched_preferred_nodes:
        top_node = chosen_result.matched_preferred_nodes[0]
        if chosen_result.reordered:
            pref_note = f"，首选节点置顶：{top_node}"
        else:
            pref_note = f"，匹配节点：{top_node}"
    if selected_node_applied:
        pref_note += f"，已自动选择：{selected_node_applied}"

    logger.info(
        "Update succeeded: %d proxies, url=%s%s",
        chosen_result.proxy_count,
        redact_url(chosen_url),
        pref_note,
    )
    notify(
        "FlClash 订阅已更新",
        f"共 {chosen_result.proxy_count} 个节点，代理健康检查通过{pref_note}。",
    )
    return 0


def run_ios_import(
    cfg: AppConfig,
    logger: logging.Logger,
    *,
    timeout_seconds: int = 300,
    refresh: bool = False,
) -> int:
    """Serve a temporary LAN QR/1-tap page for Shadowrocket 3.1 & 3.2 import."""
    state = load_state(cfg.state_dir)
    sub_url: str | None = None

    if not refresh:
        cached = state.get("last_url")
        if isinstance(cached, str) and cached.strip():
            sub_url = cached.strip()
        if not sub_url and cfg.profile_id:
            db_url = read_current_profile_url(cfg.flclash_data_dir, cfg.profile_id)
            if db_url:
                sub_url = db_url.strip()

    if not sub_url:
        if not cfg.tutorial_url:
            msg = "未找到可用的订阅链接，且未在 config.json 中配置 tutorial_url。"
            logger.error(msg)
            print(f"[ERROR] {msg}")
            return 1
        logger.info(
            "Refreshing subscription URL via browser for iOS import: %s",
            redact_url(cfg.tutorial_url),
        )
        try:
            sub_url = extract_subscription_url_via_browser(
                tutorial_url=cfg.tutorial_url,
                profile_dir=cfg.browser_profile_dir,
                browser_channel=cfg.browser_channel,
                login_wait_seconds=cfg.login_wait_seconds,
            )
        except Exception as exc:
            logger.error("Failed to retrieve subscription URL for iOS import: %s", exc)
            print(f"[ERROR] 获取订阅链接失败：{exc}")
            return 1
        state["last_url"] = sub_url
        save_state(cfg.state_dir, state)

    logger.info("Starting temporary LAN iOS import page for %s", redact_url(sub_url))
    serve_ios_import_page(sub_url, timeout_seconds=timeout_seconds)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flclash-auto-update",
        description="Deadlock-safe FlClash profile auto-updater for Windows.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--force",
        action="store_true",
        help="Skip running/health check and force an immediate profile update.",
    )
    mode.add_argument(
        "--check-only",
        action="store_true",
        help="Check FlClash and proxy health without modifying anything.",
    )
    mode.add_argument(
        "--setup-login",
        action="store_true",
        help="Open an isolated browser window for one-time manual login.",
    )
    mode.add_argument(
        "--install-task",
        action="store_true",
        help="Register logon (+45s) and daily Windows Task Scheduler tasks.",
    )
    mode.add_argument(
        "--uninstall-task",
        action="store_true",
        help="Remove registered Windows Task Scheduler tasks.",
    )
    mode.add_argument(
        "--launch",
        action="store_true",
        help="Update profile (respecting launch cooldown) and then launch FlClash.",
    )
    mode.add_argument(
        "--create-shortcut",
        action="store_true",
        help="Create a Desktop shortcut with FlClash's icon pointing to --launch.",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Watch for fresh FlClash launches in the background and auto-update.",
    )
    mode.add_argument(
        "--install-watcher",
        action="store_true",
        help="Register logon Task Scheduler entry for the background process watcher.",
    )
    mode.add_argument(
        "--uninstall-watcher",
        action="store_true",
        help="Remove the background process watcher scheduled task.",
    )
    mode.add_argument(
        "--ios-import",
        action="store_true",
        help="Start a temporary LAN QR/1-tap import page for iOS Shadowrocket (3.1 & 3.2).",
    )
    mode.add_argument(
        "--sync-relay-cookie",
        action="store_true",
        help="Extract cookies from the isolated browser profile and push them to your self-hosted relay.",
    )
    parser.add_argument(
        "--force-login",
        action="store_true",
        help="Force fresh manual browser login before --sync-relay-cookie.",
    )
    parser.add_argument(
        "--ios-timeout",
        type=int,
        default=300,
        help="Auto-shutdown timeout in seconds for --ios-import (default: 300).",
    )
    parser.add_argument(
        "--ios-refresh",
        action="store_true",
        help="Force refreshing subscription URL via browser before --ios-import.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (defaults to repo root or %%LOCALAPPDATA%%\\FlClashAutoUpdate).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    config_path: Path | None = args.config.resolve() if args.config else None
    cfg = load_config(config_path)
    logger = setup_logging(cfg.state_dir, verbose=args.verbose)

    try:
        if args.check_only:
            return run_check_only(cfg, logger)
        if args.setup_login:
            return run_setup_login(cfg, logger)
        if args.install_task:
            return install_tasks(cfg, config_path, logger)
        if args.uninstall_task:
            return uninstall_tasks(logger)
        if args.launch:
            return run_launch(cfg, logger)
        if args.create_shortcut:
            return run_create_shortcut(cfg, config_path, logger)
        if args.watch:
            return run_watch(cfg, logger)
        if args.install_watcher:
            return install_watcher(cfg, config_path, logger)
        if args.uninstall_watcher:
            return uninstall_watcher(logger)
        if args.ios_import:
            return run_ios_import(
                cfg,
                logger,
                timeout_seconds=args.ios_timeout,
                refresh=args.ios_refresh,
            )
        if args.sync_relay_cookie:
            return sync_relay_cookie(cfg, logger, force_login=args.force_login)
        return run_update(cfg, force=args.force, logger=logger)
    except Exception as exc:
        logger.exception("Unhandled error: %s", exc)
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
