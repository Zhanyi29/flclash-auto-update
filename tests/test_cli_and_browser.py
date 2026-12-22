"""Unit tests for flclash_auto_update.browser_auth and flclash_auto_update.cli."""

from __future__ import annotations

import hashlib
import io
import logging
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from flclash_auto_update import cli
from flclash_auto_update.browser_auth import extract_sub_url_from_html_or_dom
from flclash_auto_update.config import AppConfig, load_state, save_state
from flclash_auto_update.fetcher import FetchResult


class _FakeLocator:
    def __init__(self, values: list[str]) -> None:
        self._values = values

    def count(self) -> int:
        return len(self._values)

    def nth(self, idx: int) -> _FakeLocatorItem:
        return _FakeLocatorItem(self._values[idx])


class _FakeLocatorItem:
    def __init__(self, value: str) -> None:
        self._value = value

    def get_attribute(self, _attr: str) -> str:
        return self._value


class _FakePage:
    def __init__(
        self,
        locators: dict[str, list[str]] | None = None,
        html_content: str = "",
        url: str = "https://panel.example.test/user/tutorial",
    ) -> None:
        self._locators = locators or {}
        self._html = html_content
        self.url = url

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self._locators.get(selector, []))

    def content(self) -> str:
        return self._html


def _make_fetch_result(payload: bytes, proxy_count: int = 5) -> FetchResult:
    return FetchResult(
        raw_bytes=payload,
        sha256=hashlib.sha256(payload).hexdigest(),
        proxy_count=proxy_count,
        matched_preferred_nodes=["JP-01"],
        reordered=True,
    )


class TestBrowserAuthExtraction(unittest.TestCase):
    def test_extract_from_href_clash_scheme(self) -> None:
        uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fabc%3Fclash%3D1"
        page = _FakePage(locators={'a[href^="clash://" i]': [uri]})
        self.assertEqual(
            extract_sub_url_from_html_or_dom(page),
            "https://sub.example.test/link/abc?clash=1",
        )

    def test_extract_from_data_clipboard_text(self) -> None:
        direct_url = "https://sub.example.test/link/tok123?clash=1&amp;flag=meta"
        page = _FakePage(locators={"[data-clipboard-text]": [direct_url]})
        self.assertEqual(
            extract_sub_url_from_html_or_dom(page),
            "https://sub.example.test/link/tok123?clash=1&flag=meta",
        )

    def test_extract_from_html_regex_fallback(self) -> None:
        html_doc = (
            "<html><script>"
            "const link = 'flclash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fzz%3Fclash%3D1';"
            "</script></html>"
        )
        page = _FakePage(html_content=html_doc)
        self.assertEqual(
            extract_sub_url_from_html_or_dom(page),
            "https://sub.example.test/link/zz?clash=1",
        )

    def test_extract_from_html_direct_link_fallback(self) -> None:
        html_doc = (
            '<html><body><span data-x="1">https://sub.example.test/link/abc99?clash=1</span></body></html>'
        )
        page = _FakePage(html_content=html_doc)
        self.assertEqual(
            extract_sub_url_from_html_or_dom(page),
            "https://sub.example.test/link/abc99?clash=1",
        )

    def test_extract_returns_none_when_no_link_present(self) -> None:
        page = _FakePage(html_content="<html><body>Welcome</body></html>")
        self.assertIsNone(extract_sub_url_from_html_or_dom(page))


class TestCliWorkflows(unittest.TestCase):
    def _make_cfg(self, tmp: Path) -> AppConfig:
        data_dir = tmp / "clash-data"
        (data_dir / "profiles").mkdir(parents=True, exist_ok=True)
        state_dir = tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        exe = tmp / "FlClash.exe"
        exe.write_bytes(b"stub")
        return AppConfig(
            tutorial_url="https://panel.example.test/user/tutorial",
            flclash_exe=exe,
            flclash_data_dir=data_dir,
            profile_id="123456",
            mixed_port=7890,
            state_dir=state_dir,
        )

    def _null_logger(self) -> logging.Logger:
        logger = logging.getLogger("test_flclash_cli")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())
        logger.setLevel(logging.DEBUG)
        return logger

    def test_run_update_tier1_fast_path_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.profile_path.write_bytes(b"old-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/v1"})
            new_res = _make_fetch_result(b"new-profile-yaml")

            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=True), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", side_effect=[False, True]
            ), mock.patch("flclash_auto_update.cli.stop_flclash") as m_stop, mock.patch(
                "flclash_auto_update.cli._fetch_profile", return_value=new_res
            ) as m_fetch, mock.patch(
                "flclash_auto_update.cli.extract_subscription_url_via_browser"
            ) as m_browser, mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ) as m_start, mock.patch(
                "flclash_auto_update.cli.notify"
            ) as m_notify:
                rc = cli.run_update(cfg, force=False, logger=self._null_logger())

            self.assertEqual(rc, 0)
            m_stop.assert_called_once()
            m_fetch.assert_called_once_with(cfg, "https://sub.example.test/link/v1")
            m_browser.assert_not_called()
            m_start.assert_called_once()
            m_notify.assert_called_once()
            self.assertEqual(cfg.profile_path.read_bytes(), b"new-profile-yaml")
            saved = load_state(cfg.state_dir)
            self.assertEqual(saved["last_sha256"], new_res.sha256)
            self.assertEqual(saved["last_proxy_count"], 5)

    def test_run_update_tier2_fallback_on_identical_tier1_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            old_bytes = b"identical-profile"
            cfg.profile_path.write_bytes(old_bytes)
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/old"})

            tier1_res = _make_fetch_result(old_bytes)
            tier2_res = _make_fetch_result(b"rotated-new-profile", proxy_count=8)

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile",
                side_effect=[tier1_res, tier2_res],
            ) as m_fetch, mock.patch(
                "flclash_auto_update.cli.extract_subscription_url_via_browser",
                return_value="https://sub.example.test/link/new",
            ) as m_browser, mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.notify"
            ):
                rc = cli.run_update(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 0)
            m_browser.assert_called_once()
            self.assertEqual(m_fetch.call_count, 2)
            self.assertEqual(cfg.profile_path.read_bytes(), b"rotated-new-profile")
            saved = load_state(cfg.state_dir)
            self.assertEqual(saved["last_url"], "https://sub.example.test/link/new")
            self.assertEqual(saved["last_proxy_count"], 8)

    def test_run_update_tier2_fallback_on_tier1_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.profile_path.write_bytes(b"old-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/dead"})
            tier2_res = _make_fetch_result(b"fresh-after-tier1-error", proxy_count=6)

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile",
                side_effect=[RuntimeError("HTTP 403"), tier2_res],
            ), mock.patch(
                "flclash_auto_update.cli.extract_subscription_url_via_browser",
                return_value="https://sub.example.test/link/fresh",
            ) as m_browser, mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.notify"
            ):
                rc = cli.run_update(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 0)
            m_browser.assert_called_once()
            self.assertEqual(cfg.profile_path.read_bytes(), b"fresh-after-tier1-error")

    def test_run_update_rolls_back_on_post_restart_health_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.profile_path.write_bytes(b"old-working-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/bad"})
            bad_new_res = _make_fetch_result(b"bad-new-profile")

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile", return_value=bad_new_res
            ), mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=False
            ), mock.patch(
                "flclash_auto_update.cli.rollback_profile", return_value=True
            ) as m_rollback, mock.patch(
                "flclash_auto_update.cli.notify"
            ) as m_notify:
                rc = cli.run_update(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 1)
            m_rollback.assert_called_once()
            self.assertEqual(m_rollback.call_args.args[0], cfg.profile_path)
            self.assertEqual(m_rollback.call_args.args[1].read_bytes(), b"old-working-profile")
            m_notify.assert_called_once()
            self.assertIn("回滚", m_notify.call_args.args[0])

    def test_run_update_does_not_overwrite_last_url_when_tier2_fetch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.profile_path.write_bytes(b"old-profile")
            original_url = "https://sub.example.test/link/known-good"
            save_state(cfg.state_dir, {"last_url": original_url})

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile",
                side_effect=[RuntimeError("temp glitch"), RuntimeError("tier2 bad yaml")],
            ), mock.patch(
                "flclash_auto_update.cli.extract_subscription_url_via_browser",
                return_value="https://sub.example.test/link/unvalidated",
            ), mock.patch("flclash_auto_update.cli.notify"):
                rc = cli.run_update(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 1)
            self.assertEqual(load_state(cfg.state_dir).get("last_url"), original_url)

    def test_run_update_does_not_swallow_unrelated_runtime_error_with_lock_substring(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            with mock.patch(
                "flclash_auto_update.cli._run_update_locked",
                side_effect=RuntimeError("unexpected deadlock inside update"),
            ):
                rc = cli.run_update(cfg, force=True, logger=self._null_logger())
            self.assertEqual(rc, 1)

    def test_run_update_skips_when_healthy_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=True), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), mock.patch("flclash_auto_update.cli.stop_flclash") as m_stop:
                rc = cli.run_update(cfg, force=False, logger=self._null_logger())
            self.assertEqual(rc, 0)
            m_stop.assert_not_called()

    def test_check_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            buf = io.StringIO()
            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=True), mock.patch(
                "flclash_auto_update.cli.get_system_proxy_enabled", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), redirect_stdout(buf):
                rc = cli.run_check_only(cfg, self._null_logger())
            self.assertEqual(rc, 0)
            self.assertIn("Proxy health    : OK", buf.getvalue())

            buf2 = io.StringIO()
            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=False), mock.patch(
                "flclash_auto_update.cli.get_system_proxy_enabled", return_value=False
            ), redirect_stdout(buf2):
                rc2 = cli.run_check_only(cfg, self._null_logger())
            self.assertEqual(rc2, 1)
            self.assertIn("skipped", buf2.getvalue())

    def test_cli_help_flag(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        out = buf.getvalue()
        self.assertIn("--force", out)
        self.assertIn("--check-only", out)
        self.assertIn("--setup-login", out)
        self.assertIn("--install-task", out)
        self.assertIn("--uninstall-task", out)


if __name__ == "__main__":
    unittest.main()
