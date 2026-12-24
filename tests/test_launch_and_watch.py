"""Comprehensive unit tests for --launch (Mode A) and --watch (Mode B) auto-trigger features."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from flclash_auto_update import cli, flclash_ctl
from flclash_auto_update.config import AppConfig, load_config, load_state, save_state
from flclash_auto_update.fetcher import FetchResult
from flclash_auto_update.flclash_ctl import SingleInstanceLock


def _make_fetch_result(
    payload: bytes, proxy_count: int = 4, selected_node: str | None = None
) -> FetchResult:
    return FetchResult(
        raw_bytes=payload,
        sha256=hashlib.sha256(payload).hexdigest(),
        proxy_count=proxy_count,
        matched_preferred_nodes=["JP-01"],
        reordered=True,
        selected_node=selected_node,
    )


def _make_config(
    root: Path,
    *,
    profile_id: str = "1234567890",
    tutorial_url: str = "https://panel.example.test/user/tutorial",
    launch_cooldown_minutes: int = 30,
    watch_poll_seconds: float = 0.5,
    watch_startup_grace_seconds: float = 0.0,
    watch_update_on_new_day: bool = True,
) -> AppConfig:
    data_dir = root / "clash"
    (data_dir / "profiles").mkdir(parents=True, exist_ok=True)
    exe = root / "FlClash.exe"
    exe.write_bytes(b"stub")
    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        tutorial_url=tutorial_url,
        flclash_exe=exe,
        flclash_data_dir=data_dir,
        profile_id=profile_id,
        mixed_port=7890,
        launch_cooldown_minutes=launch_cooldown_minutes,
        watch_poll_seconds=watch_poll_seconds,
        watch_startup_grace_seconds=watch_startup_grace_seconds,
        watch_update_on_new_day=watch_update_on_new_day,
        state_dir=state_dir,
    )


class TestAutoTriggerConfig(unittest.TestCase):
    def test_load_config_auto_trigger_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"APPDATA": str(root / "roaming"), "LOCALAPPDATA": str(root / "local")}
            with mock.patch.dict("os.environ", env, clear=False), mock.patch(
                "flclash_auto_update.config._resolve_config_path", return_value=None
            ), mock.patch(
                "flclash_auto_update.config._discover_flclash_exe", return_value=None
            ):
                cfg = load_config(None)
            self.assertEqual(cfg.launch_cooldown_minutes, 30)
            self.assertEqual(cfg.watch_poll_seconds, 3.0)
            self.assertEqual(cfg.watch_startup_grace_seconds, 8.0)
            self.assertTrue(cfg.watch_update_on_new_day)

    def test_load_config_auto_trigger_custom_and_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "flclash_data_dir": str(root / "clash"),
                        "state_dir": str(root / "state"),
                        "launch_cooldown_minutes": -5,
                        "watch_poll_seconds": 0.1,
                        "watch_startup_grace_seconds": -2.0,
                        "watch_update_on_new_day": False,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_file)
            self.assertEqual(cfg.launch_cooldown_minutes, 0)
            self.assertEqual(cfg.watch_poll_seconds, 0.5)
            self.assertEqual(cfg.watch_startup_grace_seconds, 0.0)
            self.assertFalse(cfg.watch_update_on_new_day)


class TestGetFlClashPids(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows-only Toolhelp32 check")
    def test_toolhelp_finds_own_python_pid(self) -> None:
        image_name = os.path.basename(sys.executable)
        pids = flclash_ctl.get_flclash_pids(image_name)
        self.assertIn(os.getpid(), pids)

    def test_fallback_to_tasklist_when_toolhelp_fails(self) -> None:
        csv_output = (
            '"FlClash.exe","1234","Console","1","100,000 K"\r\n'
            '"flclash.exe","notapid","Console","1","1 K"\r\n'
            '"Other.exe","9999","Console","1","1 K"\r\n'
            '"FLCLASH.EXE","5678","Console","1","50,000 K"\r\n'
        )
        fake_proc = subprocess.CompletedProcess(
            args=["tasklist"], returncode=0, stdout=csv_output, stderr=""
        )
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
            flclash_ctl, "_get_pids_via_toolhelp", side_effect=OSError("boom")
        ), mock.patch.object(flclash_ctl.subprocess, "run", return_value=fake_proc):
            pids = flclash_ctl.get_flclash_pids("FlClash.exe")
        self.assertEqual(pids, {1234, 5678})

    def test_tasklist_no_tasks_info_line(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["tasklist"],
            returncode=0,
            stdout="INFO: No tasks are running which match the specified criteria.\r\n",
            stderr="",
        )
        with mock.patch.object(flclash_ctl.subprocess, "run", return_value=fake_proc):
            self.assertEqual(flclash_ctl._get_pids_via_tasklist("FlClash.exe"), set())

    def test_non_windows_returns_empty_set(self) -> None:
        with mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(flclash_ctl.get_flclash_pids("FlClash.exe"), set())


class TestLaunchOnlyAndShortcut(unittest.TestCase):
    def test_launch_flclash_only_missing_exe_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.exe"
            self.assertIsNone(flclash_ctl.launch_flclash_only(missing))

    def test_launch_flclash_only_spawns_detached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "FlClash.exe"
            exe.write_bytes(b"stub")
            fake_proc = mock.Mock(pid=4242)
            with mock.patch.object(
                flclash_ctl.subprocess, "Popen", return_value=fake_proc
            ) as mock_popen:
                pid = flclash_ctl.launch_flclash_only(exe)
            self.assertEqual(pid, 4242)
            args, kwargs = mock_popen.call_args
            self.assertEqual(args[0], [str(exe)])
            self.assertEqual(kwargs["cwd"], str(exe.parent))
            self.assertTrue(kwargs["close_fds"])

    def test_create_desktop_launcher_shortcut_escapes_special_chars_and_uses_encoded_cmd(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo's $HOME 中文"
            desktop = Path(tmp) / "Desktop $dir's"
            exe = root / "FlClash's $app.exe"
            entry = root / "state's $x" / "launch_entry.py"
            pythonw = Path(tmp) / "pythonw.exe"

            captured_cmd: list[str] = []

            def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                captured_cmd.extend(cmd)
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
                flclash_ctl.subprocess, "run", side_effect=_fake_run
            ):
                lnk = flclash_ctl.create_desktop_launcher_shortcut(
                    root,
                    exe,
                    entry_script=entry,
                    pythonw_exe=pythonw,
                    desktop_dir=desktop,
                )

            self.assertEqual(lnk, desktop / "FlClash (自动更新).lnk")
            self.assertIn("-EncodedCommand", captured_cmd)
            encoded = captured_cmd[captured_cmd.index("-EncodedCommand") + 1]
            decoded = base64.b64decode(encoded).decode("utf-16-le")

            # PowerShell single quotes escape "'" as "''" and keep "$" literal.
            self.assertIn("New-Object -ComObject WScript.Shell", decoded)
            self.assertIn(str(exe).replace("'", "''") + ",0", decoded)
            self.assertIn(str(lnk).replace("'", "''"), decoded)
            self.assertIn(str(root).replace("'", "''"), decoded)
            self.assertIn(str(entry).replace("'", "''"), decoded)
            self.assertIn("$shortcut.Save()", decoded)
            # Ensure unescaped single quote isn't breaking the string literal
            self.assertIn("repo''s $HOME 中文", decoded)
            self.assertIn("Desktop $dir''s", decoded)

    def test_create_desktop_launcher_shortcut_raises_on_ps_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_proc = subprocess.CompletedProcess(
                args=["powershell.exe"], returncode=1, stdout="", stderr="access denied"
            )
            with mock.patch.object(sys, "platform", "win32"), mock.patch.object(
                flclash_ctl.subprocess, "run", return_value=fake_proc
            ):
                with self.assertRaisesRegex(RuntimeError, "access denied"):
                    flclash_ctl.create_desktop_launcher_shortcut(
                        root,
                        root / "FlClash.exe",
                        desktop_dir=root / "desk",
                    )

    def test_create_desktop_launcher_shortcut_non_windows_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(sys, "platform", "linux"):
                with self.assertRaises(RuntimeError):
                    flclash_ctl.create_desktop_launcher_shortcut(root, root / "FlClash.exe")


class TestTimestampHelpers(unittest.TestCase):
    def test_cooldown_handles_utc_local_and_naive_iso(self) -> None:
        now_utc = datetime.now(timezone.utc)
        recent_utc = (now_utc - timedelta(minutes=10)).isoformat(timespec="seconds")
        self.assertTrue(cli._is_within_cooldown({"last_updated_at": recent_utc}, 30))

        # Local offset (+08:00) representing 10 minutes ago
        tz_plus8 = timezone(timedelta(hours=8))
        recent_plus8 = (now_utc.astimezone(tz_plus8) - timedelta(minutes=10)).isoformat(
            timespec="seconds"
        )
        self.assertTrue(cli._is_within_cooldown({"last_updated_at": recent_plus8}, 30))

        # Naive ISO treated as UTC
        recent_naive = (now_utc - timedelta(minutes=5)).replace(tzinfo=None).isoformat(
            timespec="seconds"
        )
        self.assertTrue(cli._is_within_cooldown({"last_updated_at": recent_naive}, 30))

        # Expired
        old_utc = (now_utc - timedelta(minutes=45)).isoformat(timespec="seconds")
        self.assertFalse(cli._is_within_cooldown({"last_updated_at": old_utc}, 30))

        # Disabled cooldown
        self.assertFalse(cli._is_within_cooldown({"last_updated_at": recent_utc}, 0))

        # Future clock skew does not suppress indefinitely
        future_utc = (now_utc + timedelta(minutes=10)).isoformat(timespec="seconds")
        self.assertFalse(cli._is_within_cooldown({"last_updated_at": future_utc}, 30))

        # Missing / invalid
        self.assertFalse(cli._is_within_cooldown({}, 30))
        self.assertFalse(cli._is_within_cooldown({"last_updated_at": "not-a-date"}, 30))

    def test_is_new_local_day(self) -> None:
        self.assertTrue(cli._is_new_local_day({}))
        self.assertTrue(cli._is_new_local_day({"last_updated_at": "bad"}))

        now_local = datetime.now().astimezone()
        same_day = now_local.astimezone(timezone.utc).isoformat(timespec="seconds")
        self.assertFalse(cli._is_new_local_day({"last_updated_at": same_day}))

        yesterday = (now_local - timedelta(days=1)).astimezone(timezone.utc).isoformat(
            timespec="seconds"
        )
        self.assertTrue(cli._is_new_local_day({"last_updated_at": yesterday}))

    def test_self_restart_window(self) -> None:
        self.assertFalse(cli._is_within_self_restart_window({}, 60.0))
        self.assertFalse(cli._is_within_self_restart_window({"last_self_restart_ts": "abc"}, 60.0))
        self.assertTrue(
            cli._is_within_self_restart_window({"last_self_restart_ts": time.time() - 5.0}, 60.0)
        )
        self.assertFalse(
            cli._is_within_self_restart_window({"last_self_restart_ts": time.time() - 61.0}, 60.0)
        )
        # Future timestamp (clock skew backward) returns False
        self.assertFalse(
            cli._is_within_self_restart_window({"last_self_restart_ts": time.time() + 10.0}, 60.0)
        )


class TestRunLaunchModeA(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test_launch_mode")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def test_already_running_healthy_focuses_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            with mock.patch.object(cli, "is_flclash_running", return_value=True), mock.patch.object(
                cli, "check_proxy_health", return_value=True
            ), mock.patch.object(
                cli, "launch_flclash_only", return_value=111
            ) as mock_launch, mock.patch.object(cli, "run_update") as mock_update:
                rc = cli.run_launch(cfg, self.logger)
            self.assertEqual(rc, 0)
            mock_launch.assert_called_once_with(cfg.flclash_exe)
            mock_update.assert_not_called()

    def test_already_running_unhealthy_releases_lock_before_run_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            lock_acquired_inside = False

            def _fake_update(c: AppConfig, force: bool, logger: logging.Logger) -> int:
                nonlocal lock_acquired_inside
                # Must NOT deadlock on updater.lock!
                with SingleInstanceLock(c.state_dir / "updater.lock"):
                    lock_acquired_inside = True
                return 0 if force else 1

            with mock.patch.object(cli, "is_flclash_running", return_value=True), mock.patch.object(
                cli, "check_proxy_health", return_value=False
            ), mock.patch.object(cli, "run_update", side_effect=_fake_update) as mock_update:
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            mock_update.assert_called_once()
            self.assertTrue(lock_acquired_inside)

    def test_cooldown_active_launches_directly_when_profile_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), launch_cooldown_minutes=30)
            cfg.profile_path.write_bytes(b"existing")
            recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(
                timespec="seconds"
            )
            save_state(cfg.state_dir, {"last_updated_at": recent})

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ) as mock_disable, mock.patch.object(cli, "_fetch_profile") as mock_fetch, mock.patch.object(
                cli, "launch_flclash_only", return_value=222
            ) as mock_launch:
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            mock_disable.assert_not_called()
            mock_fetch.assert_not_called()
            mock_launch.assert_called_once_with(cfg.flclash_exe)
            self.assertIn("last_self_restart_ts", load_state(cfg.state_dir))

    def test_tier1_success_skips_browser_and_writes_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), launch_cooldown_minutes=0)
            cfg.profile_path.write_bytes(b"old-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/t1"})
            new_bytes = b"proxies:\n  - name: JP-01\n"
            res = _make_fetch_result(
                new_bytes, proxy_count=7, selected_node="美国-BGP-01【优化】"
            )

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ) as mock_disable, mock.patch.object(
                cli, "_fetch_profile", return_value=res
            ) as mock_fetch, mock.patch.object(
                cli, "backup_database", return_value=cfg.backup_dir / "db_bak.sqlite"
            ) as mock_db_bak, mock.patch.object(
                cli, "set_profile_selected_node", return_value=True
            ) as mock_set_node, mock.patch.object(
                cli, "extract_subscription_url_via_browser"
            ) as mock_browser, mock.patch.object(
                cli, "launch_flclash_only", return_value=333
            ) as mock_launch, mock.patch.object(cli, "notify") as mock_notify:
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            mock_disable.assert_called_once()
            mock_fetch.assert_called_once_with(cfg, "https://sub.example.test/link/t1")
            mock_db_bak.assert_called_once_with(
                cfg.flclash_data_dir, cfg.backup_dir, keep=cfg.backup_keep
            )
            mock_set_node.assert_called_once_with(
                cfg.flclash_data_dir,
                cfg.profile_id,
                cfg.preferred_group,
                "美国-BGP-01【优化】",
            )
            mock_browser.assert_not_called()
            self.assertEqual(cfg.profile_path.read_bytes(), new_bytes)
            backups = list((cfg.state_dir / "backups").glob("*.yaml"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), b"old-profile")
            state = load_state(cfg.state_dir)
            self.assertEqual(state["last_url"], "https://sub.example.test/link/t1")
            self.assertEqual(state["last_proxy_count"], 7)
            self.assertIn("last_updated_at", state)
            self.assertIn("last_self_restart_ts", state)
            mock_launch.assert_called_once_with(cfg.flclash_exe)
            mock_notify.assert_called_once()

    def test_tier1_failure_falls_back_to_tier2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/expired"})
            new_bytes = b"proxies:\n  - name: JP-02\n"
            res = _make_fetch_result(new_bytes, proxy_count=3)

            def _fetch(_cfg: AppConfig, url: str) -> FetchResult:
                if "expired" in url:
                    raise RuntimeError("403 forbidden")
                return res

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ), mock.patch.object(cli, "_fetch_profile", side_effect=_fetch), mock.patch.object(
                cli,
                "extract_subscription_url_via_browser",
                return_value="https://sub.example.test/link/fresh",
            ) as mock_browser, mock.patch.object(
                cli, "launch_flclash_only", return_value=444
            ), mock.patch.object(cli, "notify"):
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            mock_browser.assert_called_once()
            self.assertEqual(cfg.profile_path.read_bytes(), new_bytes)
            self.assertEqual(
                load_state(cfg.state_dir)["last_url"], "https://sub.example.test/link/fresh"
            )

    def test_offline_fallback_always_launches_flclash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            cfg.profile_path.write_bytes(b"offline-cached-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/down"})

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ), mock.patch.object(
                cli, "_fetch_profile", side_effect=ConnectionError("offline")
            ), mock.patch.object(
                cli, "extract_subscription_url_via_browser", side_effect=RuntimeError("no net")
            ), mock.patch.object(
                cli, "launch_flclash_only", return_value=555
            ) as mock_launch, mock.patch.object(cli, "notify") as mock_notify:
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            # Existing profile untouched and FlClash still launched!
            self.assertEqual(cfg.profile_path.read_bytes(), b"offline-cached-profile")
            mock_launch.assert_called_once_with(cfg.flclash_exe)
            mock_notify.assert_called_once()
            self.assertIn("last_self_restart_ts", load_state(cfg.state_dir))

    def test_unexpected_exception_still_launches_flclash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/ok"})
            res = _make_fetch_result(b"proxies:\n  - name: JP-01\n")

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ), mock.patch.object(cli, "_fetch_profile", return_value=res), mock.patch.object(
                cli, "atomic_write_profile", side_effect=OSError("disk full")
            ), mock.patch.object(
                cli, "launch_flclash_only", return_value=666
            ) as mock_launch, mock.patch.object(cli, "notify"):
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            mock_launch.assert_called_once_with(cfg.flclash_exe)
            # Lock must be released after exit
            with SingleInstanceLock(cfg.state_dir / "updater.lock"):
                pass

    def test_locked_updater_still_launches_flclash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            with SingleInstanceLock(cfg.state_dir / "updater.lock"):
                with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                    cli, "launch_flclash_only", return_value=777
                ) as mock_launch, mock.patch.object(cli, "_fetch_profile") as mock_fetch:
                    rc = cli.run_launch(cfg, self.logger)
            self.assertEqual(rc, 0)
            mock_fetch.assert_not_called()
            mock_launch.assert_called_once_with(cfg.flclash_exe)

    def test_run_launch_stamps_self_restart_before_releasing_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), launch_cooldown_minutes=0)
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/t1"})
            res = _make_fetch_result(b"proxies:\n  - name: JP-01\n", proxy_count=4)
            events: list[str] = []

            real_lock_exit = SingleInstanceLock.__exit__
            real_stamp = cli._stamp_self_restart

            def _tracked_exit(self_lock: SingleInstanceLock, *args: object) -> None:
                events.append("lock_exit")
                real_lock_exit(self_lock, *args)

            def _tracked_stamp(state_dir: Path) -> None:
                events.append("stamp")
                real_stamp(state_dir)

            with mock.patch.object(cli, "is_flclash_running", return_value=False), mock.patch.object(
                cli, "disable_system_proxy"
            ), mock.patch.object(
                cli, "_fetch_profile", return_value=res
            ), mock.patch.object(
                cli, "launch_flclash_only", side_effect=lambda _exe: (events.append("launch"), 888)[1]
            ), mock.patch.object(
                cli, "_stamp_self_restart", side_effect=_tracked_stamp
            ), mock.patch.object(
                SingleInstanceLock, "__exit__", _tracked_exit
            ), mock.patch.object(cli, "notify"):
                rc = cli.run_launch(cfg, self.logger)

            self.assertEqual(rc, 0)
            self.assertEqual(events, ["launch", "stamp", "lock_exit"])
            self.assertIn("last_self_restart_ts", load_state(cfg.state_dir))


class TestRunWatchModeB(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test_watch_mode")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def test_ignores_already_running_at_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            # initial={100}, tick1={100}, tick2={100}
            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=[{100}, {100}, {100}]
            ), mock.patch.object(cli, "run_update") as mock_update, mock.patch.object(
                cli.time, "sleep"
            ):
                rc = cli.run_watch(cfg, self.logger, max_iterations=2)
            self.assertEqual(rc, 0)
            mock_update.assert_not_called()

    def test_fresh_launch_new_day_triggers_once_and_updates_prev_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), watch_startup_grace_seconds=0.0)
            yesterday = (datetime.now().astimezone() - timedelta(days=1)).astimezone(
                timezone.utc
            ).isoformat(timespec="seconds")
            save_state(cfg.state_dir, {"last_updated_at": yesterday})

            # startup=set(), tick1={100}, after_grace={100}, post_update={200}, tick2={200}
            pid_seq = [set(), {100}, {100}, {200}, {200}]

            def _fake_update(c: AppConfig, force: bool, logger: logging.Logger) -> int:
                self.assertTrue(force)
                cli._stamp_self_restart(c.state_dir)
                return 0

            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=pid_seq
            ), mock.patch.object(
                cli, "run_update", side_effect=_fake_update
            ) as mock_update, mock.patch.object(cli.time, "sleep"):
                rc = cli.run_watch(cfg, self.logger, max_iterations=2)

            self.assertEqual(rc, 0)
            mock_update.assert_called_once()

    def test_anti_loop_guard_suppresses_when_flclash_still_restarting_next_tick(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), watch_startup_grace_seconds=0.0)
            yesterday = (datetime.now().astimezone() - timedelta(days=1)).astimezone(
                timezone.utc
            ).isoformat(timespec="seconds")
            save_state(cfg.state_dir, {"last_updated_at": yesterday})

            # startup=set(), tick1={100}, after_grace={100}, post_update=set() (still restarting!),
            # tick2={200} (new PID appears while within 60s self-restart window -> MUST suppress!)
            pid_seq = [set(), {100}, {100}, set(), {200}]

            def _fake_update(c: AppConfig, force: bool, logger: logging.Logger) -> int:
                cli._stamp_self_restart(c.state_dir)
                return 0

            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=pid_seq
            ), mock.patch.object(
                cli, "run_update", side_effect=_fake_update
            ) as mock_update, mock.patch.object(cli.time, "sleep"):
                rc = cli.run_watch(cfg, self.logger, max_iterations=2)

            self.assertEqual(rc, 0)
            mock_update.assert_called_once()

    def test_self_restart_window_suppresses_before_grace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), watch_startup_grace_seconds=5.0)
            save_state(cfg.state_dir, {"last_self_restart_ts": time.time()})

            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=[set(), {100}]
            ), mock.patch.object(cli, "run_update") as mock_update, mock.patch.object(
                cli.time, "sleep"
            ) as mock_sleep:
                rc = cli.run_watch(cfg, self.logger, max_iterations=1)

            self.assertEqual(rc, 0)
            mock_update.assert_not_called()
            mock_sleep.assert_not_called()

    def test_flclash_closed_during_grace_skips_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), watch_startup_grace_seconds=1.0)
            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=[set(), {100}, set(), set()]
            ), mock.patch.object(cli, "run_update") as mock_update, mock.patch.object(
                cli, "check_proxy_health"
            ) as mock_health, mock.patch.object(cli.time, "sleep"):
                rc = cli.run_watch(cfg, self.logger, max_iterations=1)

            self.assertEqual(rc, 0)
            mock_update.assert_not_called()
            mock_health.assert_not_called()

    def test_same_day_healthy_proxy_does_not_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            save_state(
                cfg.state_dir,
                {"last_updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
            )
            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=[set(), {100}, {100}, {100}]
            ), mock.patch.object(
                cli, "check_proxy_health", return_value=True
            ) as mock_health, mock.patch.object(cli, "run_update") as mock_update, mock.patch.object(
                cli.time, "sleep"
            ):
                rc = cli.run_watch(cfg, self.logger, max_iterations=1)

            self.assertEqual(rc, 0)
            mock_health.assert_called_once()
            mock_update.assert_not_called()

    def test_same_day_unhealthy_proxy_triggers_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), watch_update_on_new_day=False)
            with mock.patch.object(
                cli, "get_flclash_pids", side_effect=[set(), {100}, {100}, {200}]
            ), mock.patch.object(
                cli, "check_proxy_health", return_value=False
            ), mock.patch.object(
                cli, "run_update", return_value=0
            ) as mock_update, mock.patch.object(cli.time, "sleep"):
                rc = cli.run_watch(cfg, self.logger, max_iterations=1)

            self.assertEqual(rc, 0)
            mock_update.assert_called_once()

    def test_second_watcher_instance_exits_zero_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            with SingleInstanceLock(cfg.state_dir / "watcher.lock"):
                with mock.patch.object(cli, "get_flclash_pids") as mock_pids:
                    rc = cli.run_watch(cfg, self.logger, max_iterations=1)
            self.assertEqual(rc, 0)
            mock_pids.assert_not_called()


class TestWatcherTasksAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test_watcher_tasks")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())

    def test_install_watcher_schtasks_args_and_entry_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            cfg_path = Path(tmp) / "custom.json"
            fake_proc = subprocess.CompletedProcess(
                args=["schtasks.exe"], returncode=0, stdout="SUCCESS", stderr=""
            )
            buf = io.StringIO()
            with mock.patch.object(
                cli, "_run_schtasks", return_value=fake_proc
            ) as mock_schtasks, redirect_stdout(buf):
                rc = cli.install_watcher(cfg, cfg_path, self.logger)

            self.assertEqual(rc, 0)
            args = mock_schtasks.call_args[0][0]
            self.assertEqual(
                args[:9],
                [
                    "/Create",
                    "/F",
                    "/TN",
                    cli.TASK_WATCHER_NAME,
                    "/SC",
                    "ONLOGON",
                    "/DELAY",
                    "0000:15",
                    "/TR",
                ],
            )
            entry = cfg.state_dir / "watcher_entry.py"
            self.assertTrue(entry.is_file())
            content = entry.read_text(encoding="utf-8")
            self.assertIn("'--watch'", content)
            self.assertIn("'--config'", content)

    def test_uninstall_watcher_missing_task_is_ok(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["schtasks.exe"],
            returncode=1,
            stdout="",
            stderr="ERROR: The system cannot find the file specified.",
        )
        buf = io.StringIO()
        with mock.patch.object(cli, "_run_schtasks", return_value=fake_proc), redirect_stdout(buf):
            self.assertEqual(cli.uninstall_watcher(self.logger), 0)

        fake_cn = subprocess.CompletedProcess(
            args=["schtasks.exe"],
            returncode=1,
            stdout="",
            stderr="错误: 系统找不到指定的文件。",
        )
        with mock.patch.object(cli, "_run_schtasks", return_value=fake_cn), redirect_stdout(buf):
            self.assertEqual(cli.uninstall_watcher(self.logger), 0)

    def test_cli_parser_new_flags(self) -> None:
        parser = cli.build_parser()
        for flag, attr in (
            ("--launch", "launch"),
            ("--create-shortcut", "create_shortcut"),
            ("--watch", "watch"),
            ("--install-watcher", "install_watcher"),
            ("--uninstall-watcher", "uninstall_watcher"),
        ):
            parsed = parser.parse_args([flag])
            self.assertTrue(getattr(parsed, attr), flag)

        with self.assertRaises(SystemExit):
            parser.parse_args(["--launch", "--watch"])


class TestNewBatScripts(unittest.TestCase):
    def test_bat_scripts_encoding_crlf_and_chcp(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        expected = {
            "管理工具.bat": (
                'pushd "%~dp0"',
                repo_root,
                [
                    "--setup-login --verbose",
                    "--force --verbose",
                    "--check-only --verbose",
                    "--create-shortcut --verbose",
                    "--install-watcher --verbose",
                    "--uninstall-watcher --verbose",
                    "--install-task --verbose",
                    "--uninstall-task --verbose",
                    "--ios-import --verbose",
                    "--sync-relay-cookie --verbose",
                ],
            ),
            "scripts/01_首次登录绑定.bat": (
                'pushd "%~dp0.."',
                repo_root,
                ["--setup-login --verbose"],
            ),
            "scripts/02_一键更新梯子.bat": (
                'pushd "%~dp0.."',
                repo_root,
                ["--force --verbose"],
            ),
            "scripts/03_创建桌面启动快捷方式.bat": (
                'pushd "%~dp0.."',
                repo_root,
                ["--create-shortcut --verbose"],
            ),
            "scripts/advanced/安装启动监听.bat": (
                'pushd "%~dp0..\\.."',
                repo_root,
                ["--install-watcher --verbose"],
            ),
            "scripts/advanced/卸载启动监听.bat": (
                'pushd "%~dp0..\\.."',
                repo_root,
                ["--uninstall-watcher --verbose"],
            ),
            "scripts/advanced/安装定时任务.bat": (
                'pushd "%~dp0..\\.."',
                repo_root,
                ["--install-task --verbose"],
            ),
            "scripts/advanced/卸载定时任务.bat": (
                'pushd "%~dp0..\\.."',
                repo_root,
                ["--uninstall-task --verbose"],
            ),
        }

        actual_bats = {
            p.relative_to(repo_root).as_posix() for p in repo_root.rglob("*.bat")
        }
        self.assertEqual(actual_bats, set(expected.keys()))

        for rel_path, (pushd_line, expected_root, flags) in expected.items():
            path = repo_root / rel_path
            self.assertTrue(path.is_file(), f"Missing {path}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel_path} has UTF-8 BOM")
            self.assertIn(b"\r\n", raw, f"{rel_path} missing CRLF")
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), f"{rel_path} has bare LF")
            text = raw.decode("utf-8")
            self.assertIn("chcp 65001 >nul", text, f"{rel_path} missing chcp 65001 >nul")
            self.assertIn(pushd_line, text, f"{rel_path} missing {pushd_line}")

            # Verify pushd relative expression resolves to repository root.
            rel_expr = pushd_line.split('"%~dp0', 1)[1].rstrip('"').replace("\\", "/")
            resolved = (path.parent / rel_expr).resolve() if rel_expr else path.parent.resolve()
            self.assertEqual(resolved, expected_root.resolve(), f"{rel_path} pushd resolves to {resolved}")

            for flag in flags:
                self.assertIn(flag, text, f"{rel_path} missing {flag}")


if __name__ == "__main__":
    unittest.main()
