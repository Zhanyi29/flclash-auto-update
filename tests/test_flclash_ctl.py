"""Unit tests for flclash_auto_update.flclash_ctl."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from flclash_auto_update.flclash_ctl import (
    SingleInstanceLock,
    _is_process_running,
    atomic_write_profile,
    backup_database,
    backup_profile,
    check_proxy_health,
    rollback_profile,
    set_profile_selected_node,
)


class TestFlClashCtl(unittest.TestCase):
    def test_single_instance_lock_blocks_second_holder_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "updater.lock"
            with SingleInstanceLock(lock_path):
                self.assertTrue(lock_path.is_file())
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    with SingleInstanceLock(lock_path):
                        pass

            # Re-acquiring after release must succeed
            with SingleInstanceLock(lock_path):
                pass
            content = lock_path.read_text(encoding="ascii").strip()
            self.assertEqual(content, str(os.getpid()))

    def test_backup_profile_retention_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "123456.yaml"
            backup_dir = root / "backups"
            profile.write_bytes(b"v0")

            created: list[Path] = []
            for idx in range(5):
                profile.write_bytes(f"version-{idx}".encode("utf-8"))
                bp = backup_profile(profile, backup_dir, keep=3)
                assert bp is not None
                created.append(bp)
                time.sleep(0.02)

            remaining = sorted(backup_dir.glob("123456_*.yaml"))
            self.assertEqual(len(remaining), 3)
            # Oldest two must have been pruned, newest must remain with latest content
            self.assertFalse(created[0].exists())
            self.assertFalse(created[1].exists())
            self.assertTrue(created[-1].exists())
            self.assertEqual(created[-1].read_bytes(), b"version-4")

    def test_backup_profile_missing_source_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(
                backup_profile(root / "missing.yaml", root / "backups", keep=3)
            )

    def test_backup_profile_keeps_newest_even_with_identical_source_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "123456.yaml"
            backup_dir = root / "backups"
            profile.write_bytes(b"same-content")
            fixed_mtime = 1700000000.0
            os.utime(profile, (fixed_mtime, fixed_mtime))

            created: list[Path] = []
            for _ in range(4):
                bp = backup_profile(profile, backup_dir, keep=2)
                assert bp is not None
                created.append(bp)
                time.sleep(0.01)

            remaining = sorted(p.name for p in backup_dir.glob("123456_*.yaml"))
            self.assertEqual(remaining, [created[-2].name, created[-1].name])

    def test_atomic_write_profile_replaces_without_leftover_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "profiles" / "demo.yaml"
            atomic_write_profile(target, b"first")
            self.assertEqual(target.read_bytes(), b"first")

            atomic_write_profile(target, b"second-content")
            self.assertEqual(target.read_bytes(), b"second-content")
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_check_proxy_health_retry_pass_and_fail(self) -> None:
        resp_503 = httpx.Response(503, request=httpx.Request("GET", "https://example.test"))
        resp_204 = httpx.Response(204, request=httpx.Request("GET", "https://example.test"))

        fake_client = mock.MagicMock()
        fake_client.__enter__.return_value = fake_client
        fake_client.get.side_effect = [httpx.ConnectError("down"), resp_204]

        with mock.patch("flclash_auto_update.flclash_ctl.httpx.Client", return_value=fake_client), mock.patch(
            "flclash_auto_update.flclash_ctl.time.sleep"
        ) as m_sleep:
            self.assertTrue(check_proxy_health(7890, retries=2, timeout=1.0))
        self.assertEqual(fake_client.get.call_count, 2)
        m_sleep.assert_called_once()

        fake_client_fail = mock.MagicMock()
        fake_client_fail.__enter__.return_value = fake_client_fail
        fake_client_fail.get.return_value = resp_503

        with mock.patch(
            "flclash_auto_update.flclash_ctl.httpx.Client", return_value=fake_client_fail
        ), mock.patch("flclash_auto_update.flclash_ctl.time.sleep"):
            self.assertFalse(check_proxy_health(7890, retries=2, timeout=1.0))
        self.assertEqual(fake_client_fail.get.call_count, 2)

    def test_rollback_profile_restores_and_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "active.yaml"
            backup = root / "backup.yaml"
            exe = root / "FlClash.exe"
            profile.write_bytes(b"broken-yaml")
            backup.write_bytes(b"good-yaml")

            with mock.patch("flclash_auto_update.flclash_ctl.stop_flclash") as m_stop, mock.patch(
                "flclash_auto_update.flclash_ctl.start_flclash", return_value=True
            ) as m_start, mock.patch(
                "flclash_auto_update.flclash_ctl.disable_system_proxy"
            ) as m_disable:
                ok = rollback_profile(profile, backup, exe, 7890)

            self.assertTrue(ok)
            self.assertEqual(profile.read_bytes(), b"good-yaml")
            m_stop.assert_called_once()
            m_start.assert_called_once_with(exe, 7890)
            m_disable.assert_not_called()

    def test_rollback_profile_missing_backup_disables_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "active.yaml"
            missing_backup = root / "missing.yaml"
            exe = root / "FlClash.exe"

            with mock.patch("flclash_auto_update.flclash_ctl.stop_flclash") as m_stop, mock.patch(
                "flclash_auto_update.flclash_ctl.start_flclash"
            ) as m_start, mock.patch(
                "flclash_auto_update.flclash_ctl.disable_system_proxy"
            ) as m_disable:
                ok = rollback_profile(profile, missing_backup, exe, 7890)

            self.assertFalse(ok)
            m_stop.assert_called_once()
            m_start.assert_not_called()
            m_disable.assert_called_once()

    def test_is_process_running_uses_errors_replace(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["tasklist"], returncode=0, stdout="FlClash.exe 1234 Console\r\n", stderr=""
        )
        with mock.patch.object(sys, "platform", "win32"), mock.patch(
            "flclash_auto_update.flclash_ctl.subprocess.run", return_value=fake_proc
        ) as m_run:
            self.assertTrue(_is_process_running("FlClash.exe"))
        self.assertEqual(m_run.call_args.kwargs.get("errors"), "replace")

    def test_backup_database_retention_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "clash"
            backup_dir = root / "backups"
            data_dir.mkdir(parents=True)
            self.assertIsNone(backup_database(data_dir, backup_dir, keep=3))

            db_path = data_dir / "database.sqlite"
            created: list[Path] = []
            for idx in range(4):
                db_path.write_bytes(f"db-v{idx}".encode("utf-8"))
                bp = backup_database(data_dir, backup_dir, keep=2)
                assert bp is not None
                created.append(bp)
                time.sleep(0.02)

            remaining = sorted(backup_dir.glob("database_*.sqlite"))
            self.assertEqual(len(remaining), 2)
            self.assertFalse(created[0].exists())
            self.assertFalse(created[1].exists())
            self.assertEqual(created[-1].read_bytes(), b"db-v3")

    def test_set_profile_selected_node_updates_and_preserves_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "database.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY, selected_map TEXT)")
            conn.execute(
                "INSERT INTO profiles (id, selected_map) VALUES (?, ?)",
                (1774870160, json.dumps({"OtherGroup": "Node-X"}, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO profiles (id, selected_map) VALUES (?, ?)",
                (999999, json.dumps({"🔰国外流量": "Keep-Me"}, ensure_ascii=False)),
            )
            conn.commit()
            conn.close()

            with mock.patch(
                "flclash_auto_update.flclash_ctl.is_flclash_running", return_value=False
            ):
                ok = set_profile_selected_node(
                    data_dir, "1774870160", "🔰国外流量", "美国-BGP-01【优化】"
                )
            self.assertTrue(ok)

            conn = sqlite3.connect(db_path)
            raw_target = conn.execute(
                "SELECT selected_map FROM profiles WHERE id = 1774870160"
            ).fetchone()[0]
            raw_other = conn.execute(
                "SELECT selected_map FROM profiles WHERE id = 999999"
            ).fetchone()[0]
            conn.close()

            self.assertIn("美国-BGP-01【优化】", raw_target)
            self.assertNotIn(": ", raw_target)
            self.assertEqual(
                json.loads(raw_target),
                {"OtherGroup": "Node-X", "🔰国外流量": "美国-BGP-01【优化】"},
            )
            self.assertEqual(json.loads(raw_other), {"🔰国外流量": "Keep-Me"})

    def test_set_profile_selected_node_refusals_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "database.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY, selected_map TEXT)")
            conn.execute("INSERT INTO profiles (id, selected_map) VALUES (1, '{bad-json')")
            conn.execute("INSERT INTO profiles (id, selected_map) VALUES (2, '[\"not-obj\"]')")
            conn.execute("INSERT INTO profiles (id, selected_map) VALUES (3, NULL)")
            conn.commit()
            conn.close()

            # Refuses while FlClash is running
            with mock.patch(
                "flclash_auto_update.flclash_ctl.is_flclash_running", return_value=True
            ):
                self.assertFalse(set_profile_selected_node(data_dir, "3", "G", "N"))

            with mock.patch(
                "flclash_auto_update.flclash_ctl.is_flclash_running", return_value=False
            ):
                # Missing inputs
                self.assertFalse(set_profile_selected_node(data_dir, "", "G", "N"))
                self.assertFalse(set_profile_selected_node(data_dir, "3", "", "N"))
                self.assertFalse(set_profile_selected_node(data_dir, "3", "G", ""))
                # Missing row
                self.assertFalse(set_profile_selected_node(data_dir, "404", "G", "N"))
                # Invalid JSON
                self.assertFalse(set_profile_selected_node(data_dir, "1", "G", "N"))
                # Non-object JSON
                self.assertFalse(set_profile_selected_node(data_dir, "2", "G", "N"))
                # NULL selected_map initializes fresh object
                self.assertTrue(set_profile_selected_node(data_dir, "3", "G", "N"))

            conn = sqlite3.connect(db_path)
            self.assertEqual(
                conn.execute("SELECT selected_map FROM profiles WHERE id = 1").fetchone()[0],
                "{bad-json",
            )
            self.assertEqual(
                conn.execute("SELECT selected_map FROM profiles WHERE id = 2").fetchone()[0],
                '["not-obj"]',
            )
            self.assertEqual(
                json.loads(
                    conn.execute("SELECT selected_map FROM profiles WHERE id = 3").fetchone()[0]
                ),
                {"G": "N"},
            )
            conn.close()

    def test_rollback_profile_restores_yaml_and_database_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "clash"
            data_dir.mkdir(parents=True)
            profile = data_dir / "active.yaml"
            backup = root / "backup.yaml"
            db_target = data_dir / "database.sqlite"
            db_backup = root / "database_backup.sqlite"
            exe = root / "FlClash.exe"

            profile.write_bytes(b"new-bad-yaml")
            backup.write_bytes(b"old-good-yaml")
            db_target.write_bytes(b"modified-db-bytes")
            db_backup.write_bytes(b"original-db-bytes")

            with mock.patch("flclash_auto_update.flclash_ctl.stop_flclash") as m_stop, mock.patch(
                "flclash_auto_update.flclash_ctl.start_flclash", return_value=True
            ) as m_start:
                ok = rollback_profile(
                    profile,
                    backup,
                    exe,
                    7890,
                    db_backup_path=db_backup,
                    data_dir=data_dir,
                )

            self.assertTrue(ok)
            self.assertEqual(profile.read_bytes(), b"old-good-yaml")
            self.assertEqual(db_target.read_bytes(), b"original-db-bytes")
            self.assertEqual(list(data_dir.glob("*.tmp")), [])
            m_stop.assert_called_once()
            m_start.assert_called_once_with(exe, 7890)


if __name__ == "__main__":
    unittest.main()
