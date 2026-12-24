"""Unit tests for the self-hosted cloud subscription relay and PC cookie sync."""

from __future__ import annotations

import base64
import json
import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

import httpx

from flclash_auto_update import cli, relay_sync
from flclash_auto_update.config import AppConfig
from relay import server as relay_server


class TestRelayParsingAndStore(unittest.TestCase):
    def test_extract_tutorial_links_any_attribute_order(self) -> None:
        html_doc = """
        <input value="https://sub.example.test/p1?token=t1&amp;via=shadowrocket_module" id="moduleLinkValue" type="hidden">
        <input id="sublinkValue" type="hidden" value="https://sub.example.test/p1?token=t1&amp;via=shadowrocket" />
        """
        mod_url, sub_url = relay_server.extract_tutorial_links(html_doc)
        self.assertEqual(mod_url, "https://sub.example.test/p1?token=t1&via=shadowrocket_module")
        self.assertEqual(sub_url, "https://sub.example.test/p1?token=t1&via=shadowrocket")

    def test_extract_tutorial_links_import_sublink_fallback(self) -> None:
        html_doc = """
        <script>
        function importSublink(client) {
            var subUrl = 'https://sub.example.test/p2?token=t2' + '&via=' + client;
            index.oneclickImport(client, subUrl);
        }
        </script>
        """
        mod_url, sub_url = relay_server.extract_tutorial_links(html_doc)
        self.assertEqual(mod_url, "https://sub.example.test/p2?token=t2&via=shadowrocket_module")
        self.assertEqual(sub_url, "https://sub.example.test/p2?token=t2&via=shadowrocket")

    def test_cookie_store_save_load_merge_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies.json"
            store = relay_server.CookieStore(path)
            future_ts = int(time.time()) + 7200
            count = store.replace_from_list(
                [{"name": "uid", "value": "1"}, {"name": "expire_in", "value": str(future_ts)}]
            )
            self.assertEqual(count, 2)

            reloaded = relay_server.CookieStore(path)
            self.assertIn("uid=1", reloaded.header_value())
            exp_iso, hours = reloaded.expiry_info()
            self.assertIsNotNone(exp_iso)
            self.assertIsNotNone(hours)
            self.assertGreater(hours or 0.0, 1.8)

            fake_resp = httpx.Response(
                200,
                headers={"Set-Cookie": "key=new_key; Path=/; HttpOnly"},
                request=httpx.Request("GET", "https://panel.example.test/user/tutorial"),
            )
            self.assertTrue(reloaded.merge_from_response(fake_resp))
            self.assertIn("key=new_key", reloaded.header_value())


class TestRelayEngineAndHttpServer(unittest.TestCase):
    def _make_cfg(self, tmp_dir: Path) -> relay_server.RelayConfig:
        return relay_server.RelayConfig(
            host="127.0.0.1",
            port=0,
            secret_token="test_secret_token_123456",
            tutorial_url="https://panel.example.test/user/tutorial?os=iOS&client=Shadowrocket",
            public_base_url="https://relay.example.test",
            cache_ttl_seconds=600,
            state_dir=tmp_dir,
        )

    def test_engine_auto_heals_404_html_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            engine = relay_server.RelayEngine(cfg)
            engine.cookie_store.replace_from_list(
                [{"name": "uid", "value": "42"}, {"name": "expire_in", "value": str(int(time.time()) + 36000)}]
            )
            engine._state["shadowrocket_url"] = "https://sub.example.test/old?token=old&via=shadowrocket"

            html_404 = b"<!DOCTYPE html><html><title>404</title><body>404 \xe9\x94\x99\xe8\xaf\xaf</body></html>"
            tutorial_html = (
                '<input id="moduleLinkValue" value="https://sub.example.test/new?token=new&amp;via=shadowrocket_module">'
                '<input id="sublinkValue" value="https://sub.example.test/new?token=new&amp;via=shadowrocket">'
            )
            fresh_sub = b"c3M6Ly9leGFtcGxl\n"

            def fake_get(url: str, headers: dict[str, str]):
                req = httpx.Request("GET", url)
                if "/old?" in url:
                    return httpx.Response(200, content=html_404, headers={"Content-Type": "text/html"}, request=req)
                if "/user/tutorial" in url:
                    return httpx.Response(200, text=tutorial_html, headers={"Content-Type": "text/html"}, request=req)
                if "/new?" in url:
                    return httpx.Response(
                        200,
                        content=fresh_sub,
                        headers={
                            "Content-Type": "text/plain; charset=utf-8",
                            "Subscription-Userinfo": "upload=1; download=2; total=100; expire=9999999999",
                        },
                        request=req,
                    )
                raise AssertionError(f"Unexpected URL: {url}")

            with mock.patch.object(httpx.Client, "get", side_effect=lambda self_or_url, *a, **kw: fake_get(self_or_url, kw.get("headers", {}))):
                body, headers, state = engine.fetch_target("shadowrocket")
                self.assertEqual(state, "refreshed")
                self.assertEqual(body, fresh_sub)
                self.assertIn("Subscription-Userinfo", headers)

                # Subsequent call inside TTL should return cache hit without HTTP request
                body2, _, state2 = engine.fetch_target("shadowrocket")
                self.assertEqual(state2, "hit")
                self.assertEqual(body2, fresh_sub)

    def test_engine_serves_stale_when_cookie_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            engine = relay_server.RelayEngine(cfg)
            engine.cookie_store.replace_from_list([{"name": "uid", "value": "42"}])
            engine._write_cache(
                "shadowrocket",
                b"stale-payload",
                {"Content-Type": "text/plain; charset=utf-8"},
            )
            # Backdate cache entry past TTL
            meta_path = cfg.state_dir / "cache" / "shadowrocket.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["fetched_at"] = time.time() - 9999
            meta_path.write_text(json.dumps(meta), encoding="utf-8")

            login_resp = httpx.Response(
                200,
                text='<div class="cf-turnstile"></div>',
                request=httpx.Request("GET", "https://panel.example.test/auth/login"),
            )
            with mock.patch.object(httpx.Client, "get", return_value=login_resp):
                body, _, state = engine.fetch_target("shadowrocket")
            self.assertEqual(state, "stale")
            self.assertEqual(body, b"stale-payload")
            self.assertFalse(engine.status_dict()["cookie_valid"])

    def test_http_server_routes_auth_and_cookie_post(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_cfg(Path(tmp))
            server, engine = relay_server.create_relay_server(cfg)
            port = server.server_address[1]
            tok = cfg.secret_token
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with httpx.Client(trust_env=False, timeout=5.0) as client:
                    # Wrong token -> 404
                    self.assertEqual(client.get(f"http://127.0.0.1:{port}/wrongtoken123456/status").status_code, 404)
                    self.assertEqual(client.get(f"http://127.0.0.1:{port}/").status_code, 404)

                    # POST cookie
                    future_ts = int(time.time()) + 86400
                    resp = client.post(
                        f"http://127.0.0.1:{port}/{tok}/cookie",
                        json={"cookies": [{"name": "uid", "value": "9"}, {"name": "expire_in", "value": str(future_ts)}]},
                    )
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertEqual(data["cookies_saved"], 2)
                    self.assertTrue(data["has_cookies"])
                    self.assertNotIn("secret", json.dumps(data).lower())

                    # GET /ios contains permanent URLs wrapped for Shadowrocket
                    ios_resp = client.get(f"http://127.0.0.1:{port}/{tok}/ios")
                    self.assertEqual(ios_resp.status_code, 200)
                    expected_mod = f"https://relay.example.test/{tok}/shadowrocket-module"
                    expected_sub = f"https://relay.example.test/{tok}/shadowrocket"
                    self.assertIn(unquote(expected_mod), unquote(ios_resp.text))
                    b64_sub = base64.b64encode(expected_sub.encode("utf-8")).decode("ascii")
                    self.assertIn(f"sub://{b64_sub}", ios_resp.text)

                    # Mock upstream responses for 3.1 / 3.2 / clash endpoints
                    with mock.patch.object(
                        engine,
                        "fetch_target",
                        side_effect=lambda t, force_refresh=False: (
                            f"body-{t}".encode("utf-8"),
                            {"Content-Type": "text/plain; charset=utf-8"},
                            "hit",
                        ),
                    ):
                        for route in ("shadowrocket", "shadowrocket-module", "clash"):
                            r = client.get(f"http://127.0.0.1:{port}/{tok}/{route}")
                            self.assertEqual(r.status_code, 200)
                            self.assertEqual(r.text, f"body-{route}")
                            self.assertEqual(r.headers.get("X-Relay-Cache"), "hit")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)


class TestRelaySyncAndCli(unittest.TestCase):
    def test_get_cookie_hours_remaining(self) -> None:
        future_ts = int(time.time()) + 3600 * 10
        hours = relay_sync.get_cookie_hours_remaining(
            [{"name": "uid", "value": "1"}, {"name": "expire_in", "value": str(future_ts)}]
        )
        self.assertIsNotNone(hours)
        self.assertGreater(hours or 0.0, 9.8)
        self.assertIsNone(relay_sync.get_cookie_hours_remaining([]))

    def test_push_cookies_to_relay_and_cli_parser(self) -> None:
        parser = cli.build_parser()
        parsed = parser.parse_args(["--sync-relay-cookie", "--force-login"])
        self.assertTrue(parsed.sync_relay_cookie)
        self.assertTrue(parsed.force_login)

        captured: dict[str, object] = {}

        def fake_post(self_client, url: str, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs.get("json")
            return httpx.Response(
                200,
                json={"ok": True, "cookie_hours_remaining": 120.5},
                request=httpx.Request("POST", url),
            )

        with mock.patch.object(httpx.Client, "post", fake_post):
            status = relay_sync.push_cookies_to_relay(
                "https://relay.example.test",
                "tok_1234567890abcdef",
                [{"name": "uid", "value": "1"}],
            )
        self.assertTrue(status["ok"])
        self.assertEqual(captured["url"], "https://relay.example.test/tok_1234567890abcdef/cookie?verify=1")

    def test_sync_relay_cookie_requires_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cfg = AppConfig(
                tutorial_url="https://panel.example.test/user/tutorial?os=Windows&client=Flclash",
                flclash_exe=p / "FlClash.exe",
                flclash_data_dir=p / "clash",
                state_dir=p / "state",
            )
            rc = relay_sync.sync_relay_cookie(cfg, logging.getLogger("test_relay_sync"))
            self.assertEqual(rc, 1)


class TestShadowrocketSortingAndAutoSync(unittest.TestCase):
    @staticmethod
    def _make_vmess(name: str) -> str:
        payload = json.dumps({"v": "2", "ps": name, "add": "node.example.test", "port": "443"}, ensure_ascii=False)
        return "vmess://" + base64.b64encode(payload.encode("utf-8")).decode("ascii")

    @staticmethod
    def _make_ssr(name: str) -> str:
        rem = base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")
        inner = f"node.example.test:443:origin:aes-256-cfb:plain:cGFzcw/?remarks={rem}"
        return "ssr://" + base64.urlsafe_b64encode(inner.encode("utf-8")).decode("ascii").rstrip("=")

    def test_extract_uri_node_name_all_schemes(self) -> None:
        self.assertEqual(relay_server.extract_uri_node_name(self._make_vmess("🇺🇸 美国-BGP-01【优化】")), "🇺🇸 美国-BGP-01【优化】")
        self.assertEqual(
            relay_server.extract_uri_node_name("vmess://YWJj?remarks=%F0%9F%87%AF%F0%9F%87%B5%20Pro-%E6%97%A5%E6%9C%AC-BGP-01%7Cv202611&obfs=none&alterId=0"),
            "🇯🇵 Pro-日本-BGP-01|v202611",
        )
        self.assertEqual(relay_server.extract_uri_node_name("vless://id@example.test:443#%F0%9F%87%AF%F0%9F%87%B5%20Pro-%E6%97%A5%E6%9C%AC-BGP-02"), "🇯🇵 Pro-日本-BGP-02")
        self.assertEqual(relay_server.extract_uri_node_name("ss://YWVz@example.test:443#Basic-Test"), "Basic-Test")
        self.assertEqual(relay_server.extract_uri_node_name(self._make_ssr("🇭🇰 Pro-香港-家庭宽带-01|v202611")), "🇭🇰 Pro-香港-家庭宽带-01|v202611")

    def test_reorder_preserves_leading_status_and_remarks_headers(self) -> None:
        lines = [
            "STATUS=OK",
            "REMARKS=ExampleSub",
            self._make_vmess("🇸🇬 新加坡-01"),
            "vmess://YWJj?remarks=%F0%9F%87%AF%F0%9F%87%B5%20Pro-%E6%97%A5%E6%9C%AC-BGP-01%7Cv202611&obfs=none",
            self._make_vmess("🇺🇸 美国-BGP-01【优化】"),
        ]
        raw = base64.b64encode("\n".join(lines).encode("utf-8"))
        out = relay_server.reorder_shadowrocket_subscription(
            raw, relay_server._DEFAULT_PREFERRED_PATTERNS, cookie_hours_remaining=100.0, cookie_valid=True
        )
        dec = base64.b64decode(out).decode("utf-8").splitlines()
        self.assertEqual(dec[0], "STATUS=OK")
        self.assertEqual(dec[1], "REMARKS=ExampleSub")
        self.assertEqual(
            [relay_server.extract_uri_node_name(ln) for ln in dec[2:]],
            ["🇺🇸 美国-BGP-01【优化】", "🇯🇵 Pro-日本-BGP-01|v202611", "🇸🇬 新加坡-01"],
        )

    def test_reorder_shadowrocket_subscription_tiers_and_natural_sort(self) -> None:
        lines = [
            "vless://id@example.test:443#🇩🇪 德国-BGP-01【优化】",
            self._make_vmess("🇺🇸 美国-BGP-09【优化】"),
            self._make_ssr("🇭🇰 Basic-香港-家庭宽带-02|v202611"),
            self._make_vmess("🇯🇵 Pro-日本-BGP-06|v202611"),
            self._make_vmess("🇺🇸 美国-BGP-01【优化】"),
            self._make_ssr("🇭🇰 Pro-香港-家庭宽带-04|v202611"),
            self._make_vmess("🇺🇸 美国-BGP-05【优化】"),
            self._make_vmess("🇯🇵 Pro-日本-BGP-01|v202611"),
            self._make_ssr("🇭🇰 Pro-香港-家庭宽带-01|v202611"),
            self._make_vmess("🇸🇬 新加坡-01"),
        ]
        raw = base64.b64encode("\n".join(lines).encode("utf-8"))
        out = relay_server.reorder_shadowrocket_subscription(
            raw,
            relay_server._DEFAULT_PREFERRED_PATTERNS,
            reorder_enabled=True,
            cookie_hours_remaining=100.0,
            cookie_valid=True,
            warn_hours=24.0,
        )
        decoded_lines = base64.b64decode(out).decode("utf-8").splitlines()
        names = [relay_server.extract_uri_node_name(ln) for ln in decoded_lines]
        self.assertEqual(
            names,
            [
                "🇺🇸 美国-BGP-01【优化】",
                "🇺🇸 美国-BGP-05【优化】",
                "🇺🇸 美国-BGP-09【优化】",
                "🇯🇵 Pro-日本-BGP-01|v202611",
                "🇯🇵 Pro-日本-BGP-06|v202611",
                "🇭🇰 Pro-香港-家庭宽带-01|v202611",
                "🇭🇰 Pro-香港-家庭宽带-04|v202611",
                "🇭🇰 Basic-香港-家庭宽带-02|v202611",
                "🇩🇪 德国-BGP-01【优化】",
                "🇸🇬 新加坡-01",
            ],
        )

    def test_cookie_warning_injection(self) -> None:
        raw = base64.b64encode(self._make_vmess("🇺🇸 美国-BGP-01【优化】").encode("utf-8"))
        # Expiring soon (<24h)
        out_soon = relay_server.reorder_shadowrocket_subscription(
            raw, [], cookie_hours_remaining=10.5, cookie_valid=True, warn_hours=24.0
        )
        names_soon = [relay_server.extract_uri_node_name(ln) for ln in base64.b64decode(out_soon).decode("utf-8").splitlines()]
        self.assertEqual(len(names_soon), 2)
        self.assertIn("剩10h", names_soon[0])

        # Invalid/expired cookie
        out_exp = relay_server.reorder_shadowrocket_subscription(
            raw, [], cookie_hours_remaining=50.0, cookie_valid=False, warn_hours=24.0
        )
        names_exp = [relay_server.extract_uri_node_name(ln) for ln in base64.b64decode(out_exp).decode("utf-8").splitlines()]
        self.assertEqual(len(names_exp), 2)
        self.assertIn("已过期", names_exp[0])

        # Healthy cookie (>24h)
        out_ok = relay_server.reorder_shadowrocket_subscription(
            raw, [], cookie_hours_remaining=120.0, cookie_valid=True, warn_hours=24.0
        )
        names_ok = [relay_server.extract_uri_node_name(ln) for ln in base64.b64decode(out_ok).decode("utf-8").splitlines()]
        self.assertEqual(names_ok, ["🇺🇸 美国-BGP-01【优化】"])

    def test_maybe_auto_sync_relay_cookie_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            logger = logging.getLogger("test_auto_sync")
            # Unconfigured -> skips cleanly
            cfg_empty = AppConfig(tutorial_url="https://panel.example.test/user/tutorial", flclash_exe=p / "f.exe", flclash_data_dir=p / "c", state_dir=p / "s")
            with mock.patch.object(cli, "extract_cookies_from_browser_profile") as mock_ext:
                cli._maybe_auto_sync_relay_cookie(cfg_empty, logger)
                mock_ext.assert_not_called()

            # Configured -> pushes cookies
            cfg = AppConfig(
                tutorial_url="https://panel.example.test/user/tutorial",
                flclash_exe=p / "f.exe",
                flclash_data_dir=p / "c",
                state_dir=p / "s",
                relay_url="https://relay.example.test",
                relay_secret_token="tok_1234567890abcdef",
            )
            fake_cookies = [{"name": "uid", "value": "1"}, {"name": "expire_in", "value": str(int(time.time()) + 7200)}]
            with (
                mock.patch.object(cli, "extract_cookies_from_browser_profile", return_value=fake_cookies),
                mock.patch.object(cli, "push_cookies_to_relay", return_value={"ok": True, "cookie_hours_remaining": 2.0}) as mock_push,
            ):
                cli._maybe_auto_sync_relay_cookie(cfg, logger)
                mock_push.assert_called_once()

            # Network error -> swallowed gracefully (never raises)
            with (
                mock.patch.object(cli, "extract_cookies_from_browser_profile", return_value=fake_cookies),
                mock.patch.object(cli, "push_cookies_to_relay", side_effect=RuntimeError("offline")),
            ):
                cli._maybe_auto_sync_relay_cookie(cfg, logger)


if __name__ == "__main__":
    unittest.main()
