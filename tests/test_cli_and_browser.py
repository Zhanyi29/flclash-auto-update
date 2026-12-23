"""Unit tests for flclash_auto_update.browser_auth and flclash_auto_update.cli."""

from __future__ import annotations

import hashlib
import io
import logging
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from flclash_auto_update import cli
from flclash_auto_update.browser_auth import (
    _COPY_BUTTON_SELECTOR,
    _channel_profile_dir,
    _extract_sub_url_by_clicking_copy_button,
    _find_native_browser,
    _launch_native_browser_for_login,
    _poll_for_subscription_url,
    _read_url_with_playwright,
    _same_base_domain,
    extract_sub_url_from_html_or_dom,
    extract_subscription_url_via_browser,
    setup_login_session,
)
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


def _make_fetch_result(
    payload: bytes, proxy_count: int = 5, selected_node: str | None = None
) -> FetchResult:
    return FetchResult(
        raw_bytes=payload,
        sha256=hashlib.sha256(payload).hexdigest(),
        proxy_count=proxy_count,
        matched_preferred_nodes=["JP-01"],
        reordered=True,
        selected_node=selected_node,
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


class _FakeButtonItem:
    def __init__(
        self,
        text: str,
        visible: bool = True,
        on_click: object | None = None,
    ) -> None:
        self._text = text
        self._visible = visible
        self._on_click = on_click
        self.click_count = 0

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, _attr: str) -> str:
        return ""

    def click(self, timeout: int = 3000) -> None:
        _ = timeout
        self.click_count += 1
        if callable(self._on_click):
            self._on_click()


class _FakeButtonLocator:
    def __init__(self, items: list[_FakeButtonItem]) -> None:
        self._items = items

    def count(self) -> int:
        return len(self._items)

    def nth(self, idx: int) -> _FakeButtonItem:
        return self._items[idx]


class _FakeClipboardPage(_FakePage):
    def __init__(
        self,
        buttons: list[_FakeButtonItem] | None = None,
        html_content: str = "",
        url: str = "https://panel.example.test/user/tutorial",
        locators: dict[str, list[str]] | None = None,
        captured_sequence: list[str] | None = None,
    ) -> None:
        super().__init__(locators=locators, html_content=html_content, url=url)
        self._buttons = buttons or []
        self._captured_sequence = list(captured_sequence or [])
        self.captured_text = ""
        self.init_scripts: list[str] = []
        self.events: list[str] = []

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)
        self.events.append("add_init_script")

    def goto(self, url: str, **_kwargs: object) -> None:
        self.url = url
        self.events.append("goto")

    def locator(self, selector: str) -> object:
        if selector == _COPY_BUTTON_SELECTOR:
            return _FakeButtonLocator(self._buttons)
        return super().locator(selector)

    def evaluate(self, _expr: str) -> str:
        if self._captured_sequence:
            val = self._captured_sequence.pop(0)
            if val:
                self.captured_text = val
            return val
        return self.captured_text


class TestClickToCopyExtraction(unittest.TestCase):
    def test_sync_clipboard_capture_direct_url_and_button_priority(self) -> None:
        sub_url = "https://sub.example.test/link/tok123?clash=1"
        import_btn = _FakeButtonItem("一键导入 Clash 配置")
        hidden_copy_btn = _FakeButtonItem("复制 Clash 订阅链接", visible=False)
        page: _FakeClipboardPage

        def on_copy() -> None:
            page.captured_text = sub_url

        copy_btn = _FakeButtonItem("复制 Clash 订阅链接", visible=True, on_click=on_copy)
        page = _FakeClipboardPage(buttons=[import_btn, hidden_copy_btn, copy_btn])

        result = _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=1.0)
        self.assertEqual(result, sub_url)
        self.assertEqual(import_btn.click_count, 0)
        self.assertEqual(hidden_copy_btn.click_count, 0)
        self.assertEqual(copy_btn.click_count, 1)

    def test_sync_clipboard_capture_unwraps_clash_uri(self) -> None:
        uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fwrap1%3Fclash%3D1"
        page: _FakeClipboardPage

        def on_copy() -> None:
            page.captured_text = uri

        copy_btn = _FakeButtonItem("复制Clash订阅链接", on_click=on_copy)
        page = _FakeClipboardPage(buttons=[copy_btn])

        self.assertEqual(
            _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=1.0),
            "https://sub.example.test/link/wrap1?clash=1",
        )

    def test_async_ajax_delay_polls_until_captured(self) -> None:
        sub_url = "https://sub.example.test/link/async9?clash=1"
        copy_btn = _FakeButtonItem("复制 Clash 订阅链接")
        # 1st eval (pre-check): ""; 2nd & 3rd eval (after click): ""; 4th eval: URL arrives
        page = _FakeClipboardPage(
            buttons=[copy_btn],
            captured_sequence=["", "", "", sub_url],
        )

        with mock.patch("flclash_auto_update.browser_auth.time.sleep") as m_sleep:
            result = _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=5.0)

        self.assertEqual(result, sub_url)
        self.assertEqual(copy_btn.click_count, 1)
        self.assertGreaterEqual(m_sleep.call_count, 2)

    def test_click_dom_update_fallback(self) -> None:
        sub_url = "https://sub.example.test/link/domup?clash=1"
        page: _FakeClipboardPage

        def on_copy() -> None:
            page._html = f'<a href="clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fdomup%3Fclash%3D1">open</a>'

        copy_btn = _FakeButtonItem("Copy Clash Subscription", on_click=on_copy)
        page = _FakeClipboardPage(buttons=[copy_btn])

        self.assertEqual(
            _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=1.0),
            sub_url,
        )

    def test_returns_none_when_copy_button_missing(self) -> None:
        import_btn = _FakeButtonItem("一键导入 Clash 配置")
        page = _FakeClipboardPage(buttons=[import_btn])

        self.assertIsNone(
            _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=1.0)
        )
        self.assertEqual(import_btn.click_count, 0)

    def test_returns_none_when_captured_text_is_not_url(self) -> None:
        page: _FakeClipboardPage

        def on_copy() -> None:
            page.captured_text = "已复制到剪贴板"

        copy_btn = _FakeButtonItem("复制订阅链接", on_click=on_copy)
        page = _FakeClipboardPage(buttons=[copy_btn])

        with mock.patch("flclash_auto_update.browser_auth.time.sleep"):
            self.assertIsNone(
                _extract_sub_url_by_clicking_copy_button(page, timeout_seconds=0.5)
            )
        self.assertEqual(copy_btn.click_count, 1)

    def test_read_url_installs_hook_before_goto_and_clicks_copy(self) -> None:
        sub_url = "https://sub.example.test/link/viahook?clash=1"
        page: _FakeClipboardPage

        def on_copy() -> None:
            page.captured_text = sub_url

        copy_btn = _FakeButtonItem("复制 Clash 订阅链接", on_click=on_copy)
        page = _FakeClipboardPage(buttons=[copy_btn])
        events: list[str] = []

        with mock.patch(
            "flclash_auto_update.browser_auth._import_sync_playwright",
            return_value=lambda: _FakeSyncPlaywright(object()),
        ), mock.patch(
            "flclash_auto_update.browser_auth._launch_persistent_context",
            return_value=_FakeContext(page, events, "hook-test"),
        ), mock.patch("flclash_auto_update.browser_auth.time.sleep"):
            result, reason = _read_url_with_playwright(
                tutorial_url="https://panel.example.test/user/tutorial",
                profile_dir=Path(tempfile.gettempdir()) / "fake-profile",
                browser_channel="msedge",
                headless=True,
                wait_seconds=5.0,
            )

        self.assertEqual(result, sub_url)
        self.assertEqual(reason, "")
        self.assertEqual(page.events[:2], ["add_init_script", "goto"])
        self.assertEqual(len(page.init_scripts), 1)
        self.assertIn("navigator.clipboard", page.init_scripts[0])
        self.assertIn("writeText", page.init_scripts[0])
        self.assertIn("execCommand", page.init_scripts[0])
        self.assertEqual(copy_btn.click_count, 1)

    def test_read_url_skips_click_when_passive_dom_succeeds(self) -> None:
        uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fpassive%3Fclash%3D1"
        copy_btn = _FakeButtonItem("复制 Clash 订阅链接")
        page = _FakeClipboardPage(
            buttons=[copy_btn],
            locators={'a[href^="clash://" i]': [uri]},
        )
        events: list[str] = []

        with mock.patch(
            "flclash_auto_update.browser_auth._import_sync_playwright",
            return_value=lambda: _FakeSyncPlaywright(object()),
        ), mock.patch(
            "flclash_auto_update.browser_auth._launch_persistent_context",
            return_value=_FakeContext(page, events, "passive-test"),
        ):
            result, reason = _read_url_with_playwright(
                tutorial_url="https://panel.example.test/user/tutorial",
                profile_dir=Path(tempfile.gettempdir()) / "fake-profile",
                browser_channel="msedge",
                headless=True,
                wait_seconds=5.0,
            )

        self.assertEqual(result, "https://sub.example.test/link/passive?clash=1")
        self.assertEqual(reason, "")
        self.assertEqual(copy_btn.click_count, 0)

    def test_read_url_does_not_click_on_challenge_page(self) -> None:
        copy_btn = _FakeButtonItem("复制 Clash 订阅链接")
        page = _FakeClipboardPage(
            buttons=[copy_btn],
            html_content="<html><body>cf-turnstile verify you are human</body></html>",
        )
        events: list[str] = []

        with mock.patch(
            "flclash_auto_update.browser_auth._import_sync_playwright",
            return_value=lambda: _FakeSyncPlaywright(object()),
        ), mock.patch(
            "flclash_auto_update.browser_auth._launch_persistent_context",
            return_value=_FakeContext(page, events, "challenge-test"),
        ):
            result, reason = _read_url_with_playwright(
                tutorial_url="https://panel.example.test/user/tutorial",
                profile_dir=Path(tempfile.gettempdir()) / "fake-profile",
                browser_channel="msedge",
                headless=True,
                wait_seconds=5.0,
                stop_on_block=True,
            )

        self.assertIsNone(result)
        self.assertIn("human verification", reason)
        self.assertEqual(copy_btn.click_count, 0)

    def test_poll_for_subscription_url_clicks_copy_button(self) -> None:
        sub_url = "https://sub.example.test/link/pollcap?clash=1"
        page: _FakeClipboardPage

        def on_copy() -> None:
            page.captured_text = sub_url

        copy_btn = _FakeButtonItem("复制 Clash 订阅链接", on_click=on_copy)
        page = _FakeClipboardPage(buttons=[copy_btn])

        with mock.patch("flclash_auto_update.browser_auth.time.sleep"):
            result = _poll_for_subscription_url(
                page,
                "https://panel.example.test/user/tutorial",
                wait_seconds=10,
            )

        self.assertEqual(result, sub_url)
        self.assertEqual(copy_btn.click_count, 1)


class _FakeSyncPlaywright:
    def __init__(self, pw_obj: object) -> None:
        self._pw_obj = pw_obj

    def __enter__(self) -> object:
        return self._pw_obj

    def __exit__(self, *_args: object) -> bool:
        return False


class _FakeContext:
    def __init__(self, page: object, events: list[str], label: str) -> None:
        self.pages = [page]
        self._events = events
        self._label = label

    def close(self) -> None:
        self._events.append(f"close:{self._label}")


class _FakeNavPage(_FakePage):
    def __init__(
        self,
        url: str = "https://panel.example.test/user/tutorial",
        html_content: str = "",
        locators: dict[str, list[str]] | None = None,
    ) -> None:
        super().__init__(locators=locators, html_content=html_content, url=url)
        self.gotos: list[str] = []

    def goto(self, url: str, **_kwargs: object) -> None:
        self.gotos.append(url)


class TestNativeBrowserAuth(unittest.TestCase):
    def test_find_native_browser_channel_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            edge_exe = tmp_path / "msedge.exe"
            chrome_exe = tmp_path / "chrome.exe"
            edge_exe.write_bytes(b"edge")
            chrome_exe.write_bytes(b"chrome")

            def fake_candidates(channel: str) -> list[Path]:
                return [edge_exe] if channel == "msedge" else [chrome_exe]

            with mock.patch(
                "flclash_auto_update.browser_auth._native_browser_candidates",
                side_effect=fake_candidates,
            ):
                self.assertEqual(_find_native_browser("auto"), ("msedge", edge_exe))
                self.assertEqual(_find_native_browser("chrome"), ("chrome", chrome_exe))
                self.assertEqual(_find_native_browser("msedge"), ("msedge", edge_exe))
                self.assertIsNone(_find_native_browser("chromium"))

            # auto falls back to chrome when msedge is absent
            with mock.patch(
                "flclash_auto_update.browser_auth._native_browser_candidates",
                side_effect=lambda ch: [chrome_exe] if ch == "chrome" else [],
            ):
                self.assertEqual(_find_native_browser("auto"), ("chrome", chrome_exe))
                self.assertIsNone(_find_native_browser("msedge"))

    def test_channel_profile_dir_isolation(self) -> None:
        base = Path(r"C:\state\browser-profile")
        self.assertEqual(_channel_profile_dir(base, "msedge"), base / "msedge")
        self.assertEqual(_channel_profile_dir(base, "chrome"), base / "chrome")
        self.assertNotEqual(
            _channel_profile_dir(base, "msedge"),
            _channel_profile_dir(base, "chrome"),
        )
        self.assertEqual(_channel_profile_dir(base, None), base)

    def test_same_base_domain(self) -> None:
        self.assertTrue(_same_base_domain("dash.example.test", "portal.example.test"))
        self.assertTrue(_same_base_domain("example.test", "sub.example.test"))
        self.assertFalse(_same_base_domain("evil.other.test", "portal.example.test"))
        self.assertTrue(_same_base_domain("a.foo.com.cn", "b.foo.com.cn"))
        self.assertFalse(_same_base_domain("a.foo.com.cn", "b.bar.com.cn"))
        self.assertFalse(_same_base_domain("1.2.3.4", "1.2.3.5"))
        self.assertTrue(_same_base_domain("1.2.3.4", "1.2.3.4"))

    def test_launch_native_browser_for_login_args_and_wait(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "msedge"
            exe = Path(tmp) / "msedge.exe"
            exe.write_bytes(b"edge")
            url = "https://panel.example.test/user/tutorial"
            fake_proc = mock.Mock()
            buf = io.StringIO()

            with mock.patch(
                "flclash_auto_update.browser_auth.subprocess.Popen",
                return_value=fake_proc,
            ) as m_popen, mock.patch(
                "flclash_auto_update.browser_auth.notify"
            ) as m_notify, mock.patch(
                "flclash_auto_update.browser_auth.time.sleep"
            ) as m_sleep, redirect_stdout(buf):
                _launch_native_browser_for_login(exe, url, profile_dir, wait_seconds=120)

            self.assertTrue(profile_dir.is_dir())
            cmd = m_popen.call_args.args[0]
            self.assertEqual(cmd[0], str(exe))
            self.assertIn(f"--user-data-dir={profile_dir}", cmd)
            self.assertIn("--no-proxy-server", cmd)
            self.assertIn("--no-first-run", cmd)
            self.assertIn("--no-default-browser-check", cmd)
            self.assertEqual(cmd[-1], url)
            for arg in cmd:
                self.assertNotIn("enable-automation", arg.lower())
                self.assertNotIn("remote-debugging", arg.lower())
            fake_proc.wait.assert_called_once_with(timeout=120)
            m_sleep.assert_called_once_with(1.5)
            m_notify.assert_called_once()
            self.assertIn("关闭该浏览器窗口", buf.getvalue())

    def test_launch_native_browser_for_login_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "chrome"
            exe = Path(tmp) / "chrome.exe"
            exe.write_bytes(b"chrome")
            fake_proc = mock.Mock()
            fake_proc.wait.side_effect = [
                subprocess.TimeoutExpired(cmd=str(exe), timeout=10),
                0,
            ]

            with mock.patch(
                "flclash_auto_update.browser_auth.subprocess.Popen",
                return_value=fake_proc,
            ), mock.patch("flclash_auto_update.browser_auth.notify"), redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError) as ctx:
                    _launch_native_browser_for_login(
                        exe, "https://panel.example.test/user/tutorial", profile_dir, wait_seconds=10
                    )
            self.assertIn("Timed out", str(ctx.exception))
            fake_proc.terminate.assert_called_once_with()
            fake_proc.kill.assert_not_called()

    def test_launch_native_browser_for_login_timeout_kills_if_terminate_hangs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "chrome"
            exe = Path(tmp) / "chrome.exe"
            exe.write_bytes(b"chrome")
            fake_proc = mock.Mock()
            fake_proc.wait.side_effect = [
                subprocess.TimeoutExpired(cmd=str(exe), timeout=10),
                subprocess.TimeoutExpired(cmd=str(exe), timeout=5),
                -9,
            ]

            with mock.patch(
                "flclash_auto_update.browser_auth.subprocess.Popen",
                return_value=fake_proc,
            ), mock.patch("flclash_auto_update.browser_auth.notify"), redirect_stdout(io.StringIO()):
                with self.assertRaises(RuntimeError):
                    _launch_native_browser_for_login(
                        exe, "https://panel.example.test/user/tutorial", profile_dir, wait_seconds=10
                    )
            fake_proc.terminate.assert_called_once_with()
            fake_proc.kill.assert_called_once_with()

    def test_launch_native_browser_for_login_rejects_non_http_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "chrome"
            exe = Path(tmp) / "chrome.exe"
            exe.write_bytes(b"chrome")
            with mock.patch("flclash_auto_update.browser_auth.subprocess.Popen") as m_popen:
                for bad_url in (
                    "--remote-debugging-port=9222",
                    "file:///C:/Windows/System32/calc.exe",
                    "javascript:alert(1)",
                    "https://",
                    "",
                ):
                    with self.assertRaises(ValueError, msg=bad_url):
                        _launch_native_browser_for_login(exe, bad_url, profile_dir, wait_seconds=10)
            m_popen.assert_not_called()

    def test_setup_login_session_uses_native_browser_then_matching_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "browser-profile"
            edge_exe = Path(tmp) / "msedge.exe"
            edge_exe.write_bytes(b"edge")
            url = "https://panel.example.test/user/tutorial"
            sub_uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Ftok1%3Fclash%3D1"
            events: list[str] = []
            launch_calls: list[dict[str, object]] = []

            page = _FakeNavPage(url=url, locators={'a[href^="clash://" i]': [sub_uri]})

            def fake_launch_ctx(_pw: object, **kwargs: object) -> _FakeContext:
                launch_calls.append(kwargs)
                events.append(f"pw:{kwargs['browser_channel']}:headless={kwargs['headless']}")
                return _FakeContext(page, events, "setup-read")

            def fake_native_login(
                exe: Path, tutorial_url: str, profile_dir: Path, wait_seconds: int
            ) -> None:
                events.append(f"native:{exe.name}:{profile_dir.name}:{wait_seconds}")
                self.assertEqual(tutorial_url, url)

            with mock.patch(
                "flclash_auto_update.browser_auth._find_native_browser",
                return_value=("msedge", edge_exe),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_native_browser_for_login",
                side_effect=fake_native_login,
            ), mock.patch(
                "flclash_auto_update.browser_auth._import_sync_playwright",
                return_value=lambda: _FakeSyncPlaywright(object()),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_persistent_context",
                side_effect=fake_launch_ctx,
            ):
                result = setup_login_session(
                    tutorial_url=url,
                    profile_dir=profile_dir,
                    browser_channel="auto",
                    wait_seconds=240,
                )

            self.assertEqual(result, "https://sub.example.test/link/tok1?clash=1")
            self.assertEqual(
                events,
                [
                    "native:msedge.exe:msedge:240",
                    "pw:msedge:headless=True",
                    "close:setup-read",
                ],
            )
            self.assertEqual(launch_calls[0]["profile_dir"], profile_dir / "msedge")
            self.assertEqual(launch_calls[0]["browser_channel"], "msedge")

    def test_setup_login_session_retries_brief_visible_read_after_native_login(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "browser-profile"
            chrome_exe = Path(tmp) / "chrome.exe"
            chrome_exe.write_bytes(b"chrome")
            url = "https://panel.example.test/user/tutorial"
            sub_uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fvis1%3Fclash%3D1"
            events: list[str] = []

            blocked_page = _FakeNavPage(
                url=url,
                html_content="<html><body>cf-turnstile challenge</body></html>",
            )
            ok_page = _FakeNavPage(url=url, locators={'a[href^="clash://" i]': [sub_uri]})

            def fake_launch_ctx(_pw: object, **kwargs: object) -> _FakeContext:
                headless = bool(kwargs["headless"])
                events.append(f"pw:{kwargs['browser_channel']}:headless={headless}")
                return _FakeContext(blocked_page if headless else ok_page, events, f"h={headless}")

            with mock.patch(
                "flclash_auto_update.browser_auth._find_native_browser",
                return_value=("chrome", chrome_exe),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_native_browser_for_login",
                side_effect=lambda **_kw: events.append("native"),
            ), mock.patch(
                "flclash_auto_update.browser_auth._import_sync_playwright",
                return_value=lambda: _FakeSyncPlaywright(object()),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_persistent_context",
                side_effect=fake_launch_ctx,
            ):
                result = setup_login_session(url, profile_dir, browser_channel="chrome")

            self.assertEqual(result, "https://sub.example.test/link/vis1?clash=1")
            self.assertEqual(
                events,
                [
                    "native",
                    "pw:chrome:headless=True",
                    "close:h=True",
                    "pw:chrome:headless=False",
                    "close:h=False",
                ],
            )

    def test_extract_via_browser_closes_playwright_before_native_login_then_succeeds(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile_dir = Path(tmp) / "browser-profile"
            edge_exe = Path(tmp) / "msedge.exe"
            edge_exe.write_bytes(b"edge")
            url = "https://panel.example.test/user/tutorial"
            sub_uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fnew2%3Fclash%3D1"
            events: list[str] = []
            seen_profile_dirs: list[Path] = []

            expired_page = _FakeNavPage(
                url="https://panel.example.test/auth/login",
                html_content="<html><body>Please log in</body></html>",
            )
            fresh_page = _FakeNavPage(url=url, locators={'a[href^="clash://" i]': [sub_uri]})

            attempt = {"n": 0}

            def fake_launch_ctx(_pw: object, **kwargs: object) -> _FakeContext:
                attempt["n"] += 1
                seen_profile_dirs.append(kwargs["profile_dir"])
                label = f"step{attempt['n']}"
                events.append(f"pw:{label}:{kwargs['browser_channel']}:headless={kwargs['headless']}")
                page = expired_page if attempt["n"] == 1 else fresh_page
                return _FakeContext(page, events, label)

            def fake_native_login(**kwargs: object) -> None:
                events.append(f"native:{Path(kwargs['profile_dir']).name}")

            with mock.patch(
                "flclash_auto_update.browser_auth._find_native_browser",
                return_value=("msedge", edge_exe),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_native_browser_for_login",
                side_effect=fake_native_login,
            ), mock.patch(
                "flclash_auto_update.browser_auth._import_sync_playwright",
                return_value=lambda: _FakeSyncPlaywright(object()),
            ), mock.patch(
                "flclash_auto_update.browser_auth._launch_persistent_context",
                side_effect=fake_launch_ctx,
            ):
                result = extract_subscription_url_via_browser(
                    tutorial_url=url,
                    profile_dir=profile_dir,
                    browser_channel="auto",
                    login_wait_seconds=120,
                )

            self.assertEqual(result, "https://sub.example.test/link/new2?clash=1")
            self.assertEqual(
                events,
                [
                    "pw:step1:msedge:headless=True",
                    "close:step1",
                    "native:msedge",
                    "pw:step2:msedge:headless=True",
                    "close:step2",
                ],
            )
            self.assertEqual(seen_profile_dirs, [profile_dir / "msedge", profile_dir / "msedge"])

    def test_poll_post_login_redirect_accepts_same_base_domain_subdomain(self) -> None:
        tutorial_url = "https://portal.example.test/user/tutorial?os=Windows&client=Flclash"
        sub_uri = "clash://install-config?url=https%3A%2F%2Fsub.example.test%2Flink%2Fok%3Fclash%3D1"

        class _RedirectingPage(_FakePage):
            def __init__(self) -> None:
                super().__init__(url="https://login.example.test/auth/login")
                self._tick = 0
                self.gotos: list[str] = []

            def content(self) -> str:
                self._tick += 1
                if self._tick == 2:
                    self.url = "https://dash.example.test/user"
                return self._html

            def goto(self, url: str, **_kwargs: object) -> None:
                self.gotos.append(url)
                self.url = url
                self._locators = {'a[href^="clash://" i]': [sub_uri]}

        page = _RedirectingPage()
        with mock.patch("flclash_auto_update.browser_auth.time.sleep"):
            result = _poll_for_subscription_url(page, tutorial_url, wait_seconds=10)

        self.assertEqual(result, "https://sub.example.test/link/ok?clash=1")
        self.assertEqual(page.gotos, [tutorial_url])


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

    def test_auto_run_false_warns_in_check_only_launch_and_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            logger = self._null_logger()
            prefs_path = cfg.flclash_data_dir / "shared_preferences.json"
            prefs_path.write_text(
                '{"flutter.config": {"appSettingProps": {"autoRun": false}}}',
                encoding="utf-8",
            )

            buf = io.StringIO()
            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=True), mock.patch(
                "flclash_auto_update.cli.get_system_proxy_enabled", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), self.assertLogs("test_flclash_cli", level="WARNING") as cm_check, redirect_stdout(buf):
                rc = cli.run_check_only(cfg, logger)
            self.assertEqual(rc, 0)
            self.assertIn("工具 → 应用程序 → 自动运行", buf.getvalue())
            self.assertTrue(any("autoRun" in msg for msg in cm_check.output))

            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=True), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.launch_flclash_only", return_value=123
            ), self.assertLogs("test_flclash_cli", level="WARNING") as cm_launch:
                rc_launch = cli.run_launch(cfg, logger)
            self.assertEqual(rc_launch, 0)
            self.assertTrue(any("autoRun" in msg for msg in cm_launch.output))

            with mock.patch("flclash_auto_update.cli.is_flclash_running", return_value=False), self.assertLogs(
                "test_flclash_cli", level="WARNING"
            ) as cm_upd:
                rc_upd = cli._run_update_locked(cfg, force=False, logger=logger)
            self.assertEqual(rc_upd, 0)
            self.assertTrue(any("autoRun" in msg for msg in cm_upd.output))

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

    def test_fetch_profile_passes_auto_select_node_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.auto_select_node_patterns = ["美国.*优化", "美国"]
            with mock.patch(
                "flclash_auto_update.cli.fetch_and_validate_profile",
                return_value=_make_fetch_result(b"ok", selected_node="US-Opt-01"),
            ) as m_fv:
                cli._fetch_profile(cfg, "https://sub.example.test/link/v1")
            self.assertEqual(
                m_fv.call_args.kwargs["auto_select_node_patterns"],
                ["美国.*优化", "美国"],
            )

    def test_run_update_auto_selects_node_and_passes_db_backup_on_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_cfg(root)
            cfg.preferred_group = "🔰国外流量"
            cfg.auto_select_preferred_node = True
            cfg.profile_path.write_bytes(b"old-profile")
            (cfg.flclash_data_dir / "database.sqlite").write_bytes(b"db-before")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/v1"})
            new_res = _make_fetch_result(b"new-yaml", selected_node="美国-BGP-01【优化】")
            fake_db_backup = cfg.backup_dir / "database_test.sqlite"

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile", return_value=new_res
            ), mock.patch(
                "flclash_auto_update.cli.backup_database", return_value=fake_db_backup
            ) as m_db_bak, mock.patch(
                "flclash_auto_update.cli.set_profile_selected_node", return_value=True
            ) as m_set_node, mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=False
            ), mock.patch(
                "flclash_auto_update.cli.rollback_profile", return_value=True
            ) as m_rollback, mock.patch(
                "flclash_auto_update.cli.notify"
            ):
                rc = cli._run_update_locked(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 1)
            m_db_bak.assert_called_once_with(
                cfg.flclash_data_dir, cfg.backup_dir, keep=cfg.backup_keep
            )
            m_set_node.assert_called_once_with(
                cfg.flclash_data_dir,
                cfg.profile_id,
                "🔰国外流量",
                "美国-BGP-01【优化】",
            )
            m_rollback.assert_called_once()
            self.assertEqual(m_rollback.call_args.kwargs["db_backup_path"], fake_db_backup)
            self.assertEqual(m_rollback.call_args.kwargs["data_dir"], cfg.flclash_data_dir)

    def test_run_update_skips_auto_select_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            cfg.auto_select_preferred_node = False
            cfg.profile_path.write_bytes(b"old-profile")
            save_state(cfg.state_dir, {"last_url": "https://sub.example.test/link/v1"})
            new_res = _make_fetch_result(b"new-yaml", selected_node="美国-BGP-01【优化】")

            with mock.patch("flclash_auto_update.cli.stop_flclash"), mock.patch(
                "flclash_auto_update.cli._fetch_profile", return_value=new_res
            ), mock.patch(
                "flclash_auto_update.cli.backup_database"
            ) as m_db_bak, mock.patch(
                "flclash_auto_update.cli.set_profile_selected_node"
            ) as m_set_node, mock.patch(
                "flclash_auto_update.cli.start_flclash", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.check_proxy_health", return_value=True
            ), mock.patch(
                "flclash_auto_update.cli.notify"
            ):
                rc = cli._run_update_locked(cfg, force=True, logger=self._null_logger())

            self.assertEqual(rc, 0)
            m_db_bak.assert_not_called()
            m_set_node.assert_not_called()


if __name__ == "__main__":
    unittest.main()
