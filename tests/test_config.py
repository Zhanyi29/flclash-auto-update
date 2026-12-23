"""Unit tests for flclash_auto_update.config."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flclash_auto_update.config import (
    DEFAULT_HEALTH_CHECK_URL,
    DEFAULT_MIXED_PORT,
    AppConfig,
    load_config,
    load_state,
    read_current_profile_url,
    read_flclash_auto_run,
    redact_url,
    save_state,
)

_TEST_IPV4 = ".".join(("203", "0", "113", "10"))
_TEST_TOKEN = "abc123def456ghi789"
_TEST_PATH_TOKEN = "AbCdEf123456GhIj"


class TestConfig(unittest.TestCase):
    def test_load_config_from_file_and_shared_preferences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "clash data"
            data_dir.mkdir(parents=True)
            state_dir = root / "state dir"
            exe_path = root / "FlClash.exe"
            exe_path.write_bytes(b"stub")

            prefs = {
                "flutter.config": json.dumps(
                    {
                        "currentProfileId": "111222333444",
                        "patchClashConfig": {"mixed-port": 17890},
                    }
                )
            }
            (data_dir / "shared_preferences.json").write_text(
                json.dumps(prefs), encoding="utf-8"
            )

            cfg_file = root / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "tutorial_url": "https://panel.example.test/user/tutorial",
                        "flclash_exe": str(exe_path),
                        "flclash_data_dir": str(data_dir),
                        "state_dir": str(state_dir),
                        "allow_insecure_ip_tls": True,
                        "backup_keep": 3,
                        "daily_schedule_time": "08:30",
                    }
                ),
                encoding="utf-8",
            )

            cfg = load_config(cfg_file)
            self.assertEqual(cfg.tutorial_url, "https://panel.example.test/user/tutorial")
            self.assertEqual(cfg.flclash_exe, exe_path)
            self.assertEqual(cfg.flclash_data_dir, data_dir)
            self.assertEqual(cfg.profile_id, "111222333444")
            self.assertEqual(cfg.mixed_port, 17890)
            self.assertTrue(cfg.allow_insecure_ip_tls)
            self.assertEqual(cfg.backup_keep, 3)
            self.assertEqual(cfg.daily_schedule_time, "08:30")
            self.assertEqual(
                cfg.profile_path, data_dir / "profiles" / "111222333444.yaml"
            )

    def test_load_config_defaults_without_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"APPDATA": str(root / "roaming"), "LOCALAPPDATA": str(root / "local")}
            with mock.patch.dict("os.environ", env, clear=False), mock.patch(
                "flclash_auto_update.config._resolve_config_path", return_value=None
            ), mock.patch(
                "flclash_auto_update.config._discover_flclash_exe", return_value=None
            ):
                cfg = load_config(None)
            self.assertEqual(cfg.mixed_port, DEFAULT_MIXED_PORT)
            self.assertEqual(cfg.health_check_url, DEFAULT_HEALTH_CHECK_URL)
            self.assertFalse(cfg.allow_insecure_ip_tls)
            self.assertEqual(cfg.state_dir, root / "local" / "FlClashAutoUpdate")

    def test_load_config_missing_explicit_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist.json"
            with self.assertRaises(FileNotFoundError):
                load_config(missing)

    def test_load_config_fallback_single_profile_id_from_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data with spaces"
            data_dir.mkdir(parents=True)
            db_path = data_dir / "database.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE profiles (id TEXT, url TEXT)")
            conn.execute(
                "INSERT INTO profiles (id, url) VALUES (?, ?)",
                ("999888777", "https://sub.example.test/link/short"),
            )
            conn.commit()
            conn.close()

            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps({"flclash_data_dir": str(data_dir)}), encoding="utf-8"
            )
            cfg = load_config(cfg_file)
            self.assertEqual(cfg.profile_id, "999888777")

    def test_redact_url_ipv4_query_tokens_and_long_path_tokens(self) -> None:
        raw = (
            f"https://user:pass@{_TEST_IPV4}:8443/link/{_TEST_PATH_TOKEN}"
            f"?token={_TEST_TOKEN}&clash=1&note=longvalue12345"
        )
        redacted = redact_url(raw)
        self.assertNotIn(_TEST_IPV4, redacted)
        self.assertNotIn(_TEST_TOKEN, redacted)
        self.assertNotIn(_TEST_PATH_TOKEN, redacted)
        self.assertNotIn("user:pass", redacted)
        self.assertNotIn("longvalue12345", redacted)
        self.assertIn("<ipv4>:8443", redacted)
        self.assertIn("/link/<redacted>", redacted)
        self.assertIn("token=<redacted>", redacted)
        self.assertIn("note=<redacted>", redacted)
        self.assertIn("clash=1", redacted)

    def test_redact_url_edge_cases(self) -> None:
        self.assertEqual(redact_url(""), "")
        self.assertEqual(redact_url("not-a-url"), "<redacted>")
        self.assertEqual(
            redact_url("https://sub.example.test/short?clash=1"),
            "https://sub.example.test/short?clash=1",
        )

    def test_load_and_save_state_roundtrip_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            self.assertEqual(load_state(state_dir), {})

            payload = {"last_url": "https://sub.example.test/a", "last_proxy_count": 12}
            save_state(state_dir, payload)
            self.assertEqual(load_state(state_dir), payload)

            (state_dir / "state.json").write_text("{broken json", encoding="utf-8")
            self.assertEqual(load_state(state_dir), {})

    def test_read_current_profile_url_sqlite_readonly_with_spaces_in_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "dir with spaces" / "sub folder"
            data_dir.mkdir(parents=True)
            db_path = data_dir / "database.sqlite"

            expected_url = f"https://sub.example.test/link/{_TEST_PATH_TOKEN}?clash=1"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY, url TEXT)")
            conn.execute(
                "INSERT INTO profiles (id, url) VALUES (?, ?)",
                (123456789, expected_url),
            )
            conn.execute(
                "INSERT INTO profiles (id, url) VALUES (?, ?)",
                (987654321, "file:///not-http"),
            )
            conn.commit()
            conn.close()

            self.assertEqual(
                read_current_profile_url(data_dir, "123456789"), expected_url
            )
            self.assertIsNone(read_current_profile_url(data_dir, "987654321"))
            self.assertIsNone(read_current_profile_url(data_dir, "000000"))
            self.assertIsNone(read_current_profile_url(data_dir, ""))

    def test_read_flclash_auto_run_states_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "clash"
            data_dir.mkdir(parents=True)
            # Missing file -> None
            self.assertIsNone(read_flclash_auto_run(data_dir))

            prefs_path = data_dir / "shared_preferences.json"
            # Explicit True
            prefs_path.write_text(
                json.dumps(
                    {"flutter.config": json.dumps({"appSettingProps": {"autoRun": True}})}
                ),
                encoding="utf-8",
            )
            self.assertIs(read_flclash_auto_run(data_dir), True)

            # Explicit False (dict form)
            prefs_path.write_text(
                json.dumps({"flutter.config": {"appSettingProps": {"autoRun": False}}}),
                encoding="utf-8",
            )
            self.assertIs(read_flclash_auto_run(data_dir), False)

            # Non-bool value -> None
            prefs_path.write_text(
                json.dumps({"flutter.config": {"appSettingProps": {"autoRun": 0}}}),
                encoding="utf-8",
            )
            self.assertIsNone(read_flclash_auto_run(data_dir))

            # Missing appSettingProps -> None
            prefs_path.write_text(
                json.dumps({"flutter.config": {"currentProfileId": "123"}}),
                encoding="utf-8",
            )
            self.assertIsNone(read_flclash_auto_run(data_dir))

            # Invalid JSON -> None
            prefs_path.write_text("{not-json", encoding="utf-8")
            self.assertIsNone(read_flclash_auto_run(data_dir))

            # OSError during is_file() -> None
            with mock.patch.object(Path, "is_file", side_effect=OSError("perm denied")):
                self.assertIsNone(read_flclash_auto_run(data_dir))

    def test_config_example_has_exact_key_parity_with_app_config(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "config.example.json"
        example_data = json.loads(example_path.read_text(encoding="utf-8"))
        app_config_fields = {f.name for f in dataclasses.fields(AppConfig)}
        self.assertEqual(set(example_data.keys()), app_config_fields)
        self.assertTrue(example_data["auto_select_preferred_node"])
        self.assertIsInstance(example_data["auto_select_node_patterns"], list)

    def test_load_config_auto_select_options_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"APPDATA": str(root / "roaming"), "LOCALAPPDATA": str(root / "local")}
            with mock.patch.dict("os.environ", env, clear=False), mock.patch(
                "flclash_auto_update.config._resolve_config_path", return_value=None
            ), mock.patch(
                "flclash_auto_update.config._discover_flclash_exe", return_value=None
            ):
                default_cfg = load_config(None)
            self.assertTrue(default_cfg.auto_select_preferred_node)
            self.assertEqual(default_cfg.auto_select_node_patterns, [])

            cfg_file = root / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "flclash_data_dir": str(root / "clash"),
                        "state_dir": str(root / "state"),
                        "auto_select_preferred_node": False,
                        "auto_select_node_patterns": ["美国.*优化", "  ", "", "US"],
                    }
                ),
                encoding="utf-8",
            )
            custom_cfg = load_config(cfg_file)
            self.assertFalse(custom_cfg.auto_select_preferred_node)
            self.assertEqual(custom_cfg.auto_select_node_patterns, ["美国.*优化", "US"])

            # Non-list value falls back to empty list
            cfg_file.write_text(
                json.dumps(
                    {
                        "flclash_data_dir": str(root / "clash"),
                        "state_dir": str(root / "state"),
                        "auto_select_node_patterns": "not-a-list",
                    }
                ),
                encoding="utf-8",
            )
            fallback_cfg = load_config(cfg_file)
            self.assertEqual(fallback_cfg.auto_select_node_patterns, [])


if __name__ == "__main__":
    unittest.main()
