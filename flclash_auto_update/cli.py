"""Command-line entry point for FlClash Auto-Update."""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .browser_auth import (
    extract_subscription_url_via_browser,
    setup_login_session,
)
from .config import (
    AppConfig,
    load_config,
    load_state,
    read_current_profile_url,
    redact_url,
    save_state,
)
from .fetcher import FetchResult, fetch_and_validate_profile
from .flclash_ctl import (
    SingleInstanceLock,
    atomic_write_profile,
    backup_profile,
    check_proxy_health,
    get_system_proxy_enabled,
    is_flclash_running,
    rollback_profile,
    start_flclash,
    stop_flclash,
)
from .notifier import notify, setup_logging

TASK_LOGON_NAME = "FlClashAutoUpdate_Logon"
TASK_DAILY_NAME = "FlClashAutoUpdate_Daily"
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


def _write_scheduled_entry_script(cfg: AppConfig, config_path: Path | None) -> Path:
    """Create a tiny launcher script so scheduled tasks work from any cwd."""
    repo_root = Path(__file__).resolve().parent.parent
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    entry_path = cfg.state_dir / "scheduled_entry.py"
    args_literal = f"['--config', {str(config_path)!r}]" if config_path else "[]"
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(repo_root)!r})\n"
        "from flclash_auto_update.cli import main\n"
        f"raise SystemExit(main({args_literal}))\n"
    )
    entry_path.write_text(script, encoding="utf-8")
    return entry_path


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


def run_check_only(cfg: AppConfig, logger: logging.Logger) -> int:
    """Check FlClash status, system proxy, and proxy health without making changes."""
    running = is_flclash_running()
    sys_proxy = get_system_proxy_enabled()
    print(f"FlClash running : {running}")
    print(f"System proxy on : {sys_proxy}")
    print(f"Mixed port      : {cfg.mixed_port}")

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

    profile_dir = cfg.state_dir / "browser-profile"
    sub_url = setup_login_session(
        tutorial_url=cfg.tutorial_url,
        profile_dir=profile_dir,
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
    notify("FlClash 登录绑定成功", "已保存登录会话与订阅链接，后续可自动更新。")
    return 0


def run_update(cfg: AppConfig, force: bool, logger: logging.Logger) -> int:
    """Execute the two-tier deadlock-safe FlClash profile update workflow."""
    lock_path = cfg.state_dir / "updater.lock"
    try:
        lock = SingleInstanceLock(lock_path)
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
    )


def _run_update_locked(cfg: AppConfig, force: bool, logger: logging.Logger) -> int:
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
        browser_profile_dir = cfg.state_dir / "browser-profile"
        try:
            tier2_url = extract_subscription_url_via_browser(
                tutorial_url=cfg.tutorial_url,
                profile_dir=browser_profile_dir,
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
    backup_dir = cfg.state_dir / "backups"
    backup_path = backup_profile(profile_path, backup_dir, keep=cfg.backup_keep)
    atomic_write_profile(profile_path, chosen_result.raw_bytes)
    logger.info(
        "Wrote profile atomically (%d bytes, backup=%s).",
        len(chosen_result.raw_bytes),
        backup_path.name if backup_path else "none",
    )

    # Step 7: Restart FlClash & verify proxy health
    started = start_flclash(cfg.flclash_exe, cfg.mixed_port, wait_timeout=15.0)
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
            rolled_back = rollback_profile(
                profile_path, backup_path, cfg.flclash_exe, cfg.mixed_port
            )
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
    save_state(cfg.state_dir, state)

    pref_note = ""
    if chosen_result.matched_preferred_nodes:
        top_node = chosen_result.matched_preferred_nodes[0]
        if chosen_result.reordered:
            pref_note = f"，首选节点置顶：{top_node}"
        else:
            pref_note = f"，匹配节点：{top_node}"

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
        return run_update(cfg, force=args.force, logger=logger)
    except Exception as exc:
        logger.exception("Unhandled error: %s", exc)
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
