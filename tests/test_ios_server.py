"""Unit tests for LAN QR/1-tap iOS Shadowrocket import server and bookmarklet."""

from __future__ import annotations

import base64
import logging
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from flclash_auto_update import cli, ios_server
from flclash_auto_update.config import AppConfig


class TestIosServer(unittest.TestCase):
    def test_build_shadowrocket_links_swaps_via_and_preserves_params(self) -> None:
        src = "https://sub.example.test/link/abc123?token=tok_xyz&via=clash&flag=1"
        step31, step32 = ios_server.build_shadowrocket_links(src)

        self.assertTrue(step31.startswith("shadowrocket://install?module="))
        decoded_mod = unquote(step31.split("module=", 1)[1])
        mod_parts = urlsplit(decoded_mod)
        mod_qs = parse_qs(mod_parts.query)
        self.assertEqual(mod_parts.scheme, "https")
        self.assertEqual(mod_parts.netloc, "sub.example.test")
        self.assertEqual(mod_qs["token"], ["tok_xyz"])
        self.assertEqual(mod_qs["via"], ["shadowrocket_module"])
        self.assertEqual(mod_qs["flag"], ["1"])

        self.assertTrue(step32.startswith("sub://"))
        decoded_sub = base64.b64decode(step32[len("sub://") :]).decode("utf-8")
        sub_parts = urlsplit(decoded_sub)
        sub_qs = parse_qs(sub_parts.query)
        self.assertEqual(sub_qs["token"], ["tok_xyz"])
        self.assertEqual(sub_qs["via"], ["shadowrocket"])
        self.assertEqual(sub_qs["flag"], ["1"])

    def test_build_shadowrocket_links_appends_via_when_missing(self) -> None:
        src = "https://sub.example.test/api?token=tok_only"
        step31, step32 = ios_server.build_shadowrocket_links(src)
        decoded_mod = unquote(step31.split("module=", 1)[1])
        decoded_sub = base64.b64decode(step32[len("sub://") :]).decode("utf-8")
        self.assertEqual(parse_qs(urlsplit(decoded_mod).query)["via"], ["shadowrocket_module"])
        self.assertEqual(parse_qs(urlsplit(decoded_sub).query)["via"], ["shadowrocket"])

    def test_render_mobile_import_page_escapes_and_has_zero_cdns(self) -> None:
        s31 = 'shadowrocket://install?module=https%3A%2F%2Fa.test%2F%22x'
        s32 = "sub://YWJj"
        html_doc = ios_server.render_mobile_import_page(s31, s32, "2026-12-24 12:00:00")
        self.assertIn('href="shadowrocket://disconnect"', html_doc)
        self.assertIn("shadowrocket://install?module=https%3A%2F%2Fa.test%2F%22x", html_doc)
        self.assertIn('href="sub://YWJj"', html_doc)
        self.assertNotIn("<script src=", html_doc.lower())
        self.assertNotIn("https://", html_doc.lower())
        self.assertNotIn("http://", html_doc.lower())

    def test_loopback_server_routes_and_clean_shutdown(self) -> None:
        sub_url = "https://sub.example.test/link/xyz?token=abc&via=clash"
        server, token, lan_url = ios_server.create_ios_import_server(
            sub_url, host="127.0.0.1", port=0, timeout_seconds=30
        )
        port = server.server_address[1]
        self.assertIn(f"/s/{token}", lan_url)

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(trust_env=False, timeout=5.0) as client:
                ok = client.get(f"http://127.0.0.1:{port}/s/{token}")
                self.assertEqual(ok.status_code, 200)
                self.assertIn("shadowrocket://disconnect", ok.text)
                self.assertIn("shadowrocket://install?module=", ok.text)
                self.assertIn("sub://", ok.text)

                qr = client.get(f"http://127.0.0.1:{port}/qr/{token}")
                self.assertEqual(qr.status_code, 200)

                wrong = client.get(f"http://127.0.0.1:{port}/s/wrongtoken")
                self.assertEqual(wrong.status_code, 404)

                root = client.get(f"http://127.0.0.1:{port}/")
                self.assertEqual(root.status_code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_cli_ios_import_parser_and_run_flow(self) -> None:
        parser = cli.build_parser()
        parsed = parser.parse_args(["--ios-import", "--ios-timeout", "120", "--ios-refresh"])
        self.assertTrue(parsed.ios_import)
        self.assertEqual(parsed.ios_timeout, 120)
        self.assertTrue(parsed.ios_refresh)

        with self.assertRaises(SystemExit):
            parser.parse_args(["--ios-import", "--force"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = AppConfig(
                tutorial_url="https://portal.example.test/user/tutorial?os=Windows&client=Flclash",
                flclash_exe=tmp_path / "FlClash.exe",
                flclash_data_dir=tmp_path / "clash",
                profile_id="123456",
                mixed_port=7890,
                health_check_url="https://www.gstatic.com/generate_204",
                health_check_timeout=5.0,
                health_check_retries=1,
                user_agent="clash.meta",
                allow_insecure_ip_tls=False,
                preferred_group="TestGroup",
                preferred_node_patterns=[],
                reorder_preferred_nodes=False,
                browser_channel="auto",
                login_wait_seconds=30,
                backup_keep=3,
                daily_schedule_time="09:00",
                state_dir=tmp_path / "state",
            )
            logger = logging.getLogger("test_ios_import")
            cached_url = "https://sub.example.test/link/cached?token=tok1&via=clash"
            with (
                mock.patch.object(cli, "load_state", return_value={"last_url": cached_url}),
                mock.patch.object(cli, "serve_ios_import_page") as mock_serve,
            ):
                rc = cli.run_ios_import(cfg, logger, timeout_seconds=45, refresh=False)
            self.assertEqual(rc, 0)
            mock_serve.assert_called_once_with(cached_url, timeout_seconds=45)

    def test_bookmarklet_contents_and_privacy(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        bm_path = repo_root / "ios" / "bookmarklet.js"
        text = bm_path.read_text(encoding="utf-8")
        lines = [line.strip() for line in text.splitlines() if line.strip().startswith("javascript:")]
        self.assertEqual(len(lines), 1)
        bm = lines[0]
        for needle in (
            "moduleLinkValue",
            "sublinkValue",
            "shadowrocket://install?module=",
            "sub://",
            "shadowrocket://disconnect",
        ):
            self.assertIn(needle, bm)
        lower = text.lower()
        for forbidden in ("zhanyi", "gwshudong", "gw树洞", "nihao.", "393575647756161024"):
            self.assertNotIn(forbidden, lower)
        self.assertIsNone(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text))


if __name__ == "__main__":
    unittest.main()
