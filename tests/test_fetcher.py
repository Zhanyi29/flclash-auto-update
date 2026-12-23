"""Unit tests for flclash_auto_update.fetcher."""

from __future__ import annotations

import ssl
import unittest
from unittest import mock

import httpx
import yaml

from flclash_auto_update.fetcher import (
    _match_preferred_nodes,
    extract_subscription_url_from_uri,
    fetch_and_validate_profile,
)

_TEST_IPV4 = ".".join(("203", "0", "113", "25"))


def _make_yaml(
    proxy_names: list[str],
    group_name: str = "ProxyGroup",
    group_type: str = "select",
) -> bytes:
    doc = {
        "proxies": [
            {"name": n, "type": "ss", "server": "node.example.test", "port": 443}
            for n in proxy_names
        ],
        "proxy-groups": [
            {"name": group_name, "type": group_type, "proxies": list(proxy_names)}
        ],
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False).encode("utf-8")


def _fake_response(content: bytes, status_code: int = 200) -> httpx.Response:
    req = httpx.Request("GET", "https://sub.example.test/link/token")
    return httpx.Response(status_code=status_code, content=content, request=req)


class TestFetcher(unittest.TestCase):
    def test_extract_subscription_url_from_supported_schemes(self) -> None:
        encoded = "https%3A%2F%2Fsub.example.test%2Flink%2Fabc%3Fclash%3D1"
        expected = "https://sub.example.test/link/abc?clash=1"

        for scheme in ("clash", "flclash", "clashmeta", "FLCLASH"):
            uri = f"{scheme}://install-config?url={encoded}&name=Demo"
            self.assertEqual(extract_subscription_url_from_uri(uri), expected)

        self.assertIsNone(extract_subscription_url_from_uri("https://example.test/x"))
        self.assertIsNone(extract_subscription_url_from_uri("clash://other?url=" + encoded))
        self.assertIsNone(extract_subscription_url_from_uri("clash://install-config?name=no-url"))
        self.assertIsNone(extract_subscription_url_from_uri("clash://install-config?url=ftp://bad"))
        self.assertIsNone(extract_subscription_url_from_uri(""))

    def test_fetch_valid_yaml_and_reorder_select_group(self) -> None:
        proxies = [
            "US-01",
            "SG-01",
            "JP-Normal",
            "Pro-日本-BGP-02",
            "Pro-日本-BGP-01",
            "剩余流量：100GB",
        ]
        payload = _make_yaml(proxies, group_name="🔰国外流量", group_type="select")

        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(payload),
        ) as m_get:
            res = fetch_and_validate_profile(
                url="https://sub.example.test/link/demo",
                preferred_group="🔰国外流量",
                preferred_node_patterns=["Pro-日本-BGP-01", "Pro-日本-BGP", "日本", "JP"],
                reorder_preferred_nodes=True,
            )

        m_get.assert_called_once()
        self.assertEqual(m_get.call_args.kwargs["verify"], True)
        self.assertEqual(res.proxy_count, 5)
        self.assertTrue(res.reordered)
        self.assertEqual(
            res.matched_preferred_nodes,
            ["Pro-日本-BGP-01", "Pro-日本-BGP-02", "JP-Normal"],
        )

        reloaded = yaml.safe_load(res.raw_bytes.decode("utf-8"))
        group_proxies = reloaded["proxy-groups"][0]["proxies"]
        self.assertEqual(
            group_proxies[:3],
            ["Pro-日本-BGP-01", "Pro-日本-BGP-02", "JP-Normal"],
        )
        self.assertEqual(len(res.sha256), 64)

    def test_fetch_rejects_html_response(self) -> None:
        html_bytes = b"  <!DOCTYPE html><html><body>Login required</body></html>"
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(html_bytes),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTML"):
                fetch_and_validate_profile("https://sub.example.test/link/demo")

    def test_fetch_rejects_fewer_than_three_real_proxies_and_notice_nodes(self) -> None:
        proxies = [
            "套餐已过期，请续费",
            "官网：example.test",
            "剩余流量：0GB",
            "Real-Node-1",
            "Real-Node-2",
        ]
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(_make_yaml(proxies)),
        ):
            with self.assertRaisesRegex(RuntimeError, "minimum 3 required"):
                fetch_and_validate_profile("https://sub.example.test/link/demo")

    def test_fetch_rejects_english_metadata_only_notice_nodes(self) -> None:
        proxies = [
            "Expire: 2027-01-01",
            "Traffic: 0GB | 100GB",
            "Sync: 2026-12-22 12:00:00",
        ]
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(_make_yaml(proxies)),
        ):
            with self.assertRaisesRegex(RuntimeError, "minimum 3 required"):
                fetch_and_validate_profile("https://sub.example.test/link/demo")

    def test_fetch_rejects_non_200_and_invalid_yaml(self) -> None:
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(b"forbidden", status_code=403),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                fetch_and_validate_profile("https://sub.example.test/link/demo")

        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(b"proxies: [unclosed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "not valid YAML"):
                fetch_and_validate_profile("https://sub.example.test/link/demo")

    def test_fetch_raw_ipv4_tls_error_respects_allow_insecure_ip_tls(self) -> None:
        url = f"https://{_TEST_IPV4}:8443/link/demo"
        req = httpx.Request("GET", url)
        tls_exc = httpx.ConnectError("certificate verify failed", request=req)
        tls_exc.__cause__ = ssl.SSLCertVerificationError("hostname mismatch")

        # Default False -> raises with opt-in hint and does NOT retry verify=False
        with mock.patch(
            "flclash_auto_update.fetcher._http_get", side_effect=tls_exc
        ) as m_get:
            with self.assertRaisesRegex(RuntimeError, "allow_insecure_ip_tls"):
                fetch_and_validate_profile(url, allow_insecure_ip_tls=False)
        self.assertEqual(m_get.call_count, 1)
        self.assertTrue(m_get.call_args.kwargs["verify"])

        # Opt-in True -> retries once with verify=False and succeeds
        valid_yaml = _make_yaml(["Node-1", "Node-2", "Node-3"])
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            side_effect=[tls_exc, _fake_response(valid_yaml)],
        ) as m_get:
            res = fetch_and_validate_profile(url, allow_insecure_ip_tls=True)
        self.assertEqual(m_get.call_count, 2)
        self.assertTrue(m_get.call_args_list[0].kwargs["verify"])
        self.assertFalse(m_get.call_args_list[1].kwargs["verify"])
        self.assertEqual(res.proxy_count, 3)

    def test_fetch_domain_tls_error_never_retries_insecure(self) -> None:
        url = "https://bad-cert.example.test/link/demo"
        req = httpx.Request("GET", url)
        tls_exc = httpx.ConnectError("certificate verify failed", request=req)

        with mock.patch(
            "flclash_auto_update.fetcher._http_get", side_effect=tls_exc
        ) as m_get:
            with self.assertRaisesRegex(RuntimeError, "TLS certificate verification failed"):
                fetch_and_validate_profile(url, allow_insecure_ip_tls=True)
        self.assertEqual(m_get.call_count, 1)

    def test_fetch_redirect_to_raw_ipv4_retries_target_when_allowed(self) -> None:
        initial_url = "https://sub.example.test/link/demo"
        ipv4_target = f"https://{_TEST_IPV4}:8443/link/final"
        tls_exc = httpx.ConnectError(
            "certificate verify failed", request=httpx.Request("GET", ipv4_target)
        )
        valid_yaml = _make_yaml(["A", "B", "C"])

        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            side_effect=[tls_exc, _fake_response(valid_yaml)],
        ) as m_get:
            res = fetch_and_validate_profile(initial_url, allow_insecure_ip_tls=True)

        self.assertEqual(res.proxy_count, 3)
        self.assertEqual(m_get.call_args_list[1].args[0], ipv4_target)
        self.assertFalse(m_get.call_args_list[1].kwargs["verify"])

    def test_fetch_refuses_insecure_ip_tls_retry_when_failed_url_is_not_https(self) -> None:
        initial_url = "https://sub.example.test/link/demo"
        http_ipv4_target = f"http://{_TEST_IPV4}:8080/link/final"
        tls_exc = httpx.ConnectError(
            "certificate verify failed", request=httpx.Request("GET", http_ipv4_target)
        )

        with mock.patch(
            "flclash_auto_update.fetcher._http_get", side_effect=tls_exc
        ) as m_get:
            with self.assertRaisesRegex(RuntimeError, "TLS certificate verification failed"):
                fetch_and_validate_profile(initial_url, allow_insecure_ip_tls=True)

        m_get.assert_called_once()
        self.assertTrue(m_get.call_args.kwargs["verify"])

    def test_fetch_rejects_invalid_url_scheme(self) -> None:
        with self.assertRaises(ValueError):
            fetch_and_validate_profile("ftp://sub.example.test/a")

    def test_tiered_regex_and_natural_sorting_with_dedup(self) -> None:
        proxies = [
            "新加坡-01",
            "德国-BGP-01【优化】",
            "香港-BGP-家庭宽带-05",
            "Pro-日本-BGP-10",
            "香港-BGP-家庭宽带-02",
            "美国-BGP-05【优化】",
            "Pro-香港-家庭宽带-02",
            "Pro-日本-BGP-02",
            "美国-BGP-01【优化】",
            "Pro-香港-家庭宽带-01",
            "美国-BGP-09【优化】",
            "香港-BGP-家庭宽带-01",
            "美国-BGP-02【优化】",
            "Pro-日本-BGP-01",
            "台湾-01",
        ]
        patterns = [
            "美国.*优化",
            "Pro.*日本",
            "Pro.*香港.*(?:家庭宽带|家宽)",
            "香港.*(?:家庭宽带|家宽)",
        ]
        expected_front = [
            "美国-BGP-01【优化】",
            "美国-BGP-02【优化】",
            "美国-BGP-05【优化】",
            "美国-BGP-09【优化】",
            "Pro-日本-BGP-01",
            "Pro-日本-BGP-02",
            "Pro-日本-BGP-10",
            "Pro-香港-家庭宽带-01",
            "Pro-香港-家庭宽带-02",
            "香港-BGP-家庭宽带-01",
            "香港-BGP-家庭宽带-02",
            "香港-BGP-家庭宽带-05",
        ]
        matched = _match_preferred_nodes(proxies, patterns)
        self.assertEqual(matched, expected_front)
        self.assertNotIn("德国-BGP-01【优化】", matched)
        self.assertEqual(len(matched), len(set(matched)))

        payload = _make_yaml(proxies, group_name="🔰国外流量", group_type="select")
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(payload),
        ):
            res = fetch_and_validate_profile(
                url="https://sub.example.test/link/tiered",
                preferred_group="🔰国外流量",
                preferred_node_patterns=patterns,
                reorder_preferred_nodes=True,
                auto_select_node_patterns=["美国.*优化", "美国"],
            )
        self.assertTrue(res.reordered)
        self.assertEqual(res.selected_node, "美国-BGP-01【优化】")
        reloaded = yaml.safe_load(res.raw_bytes.decode("utf-8"))
        group_proxies = reloaded["proxy-groups"][0]["proxies"]
        self.assertEqual(group_proxies[: len(expected_front)], expected_front)
        self.assertEqual(
            group_proxies[len(expected_front) :],
            ["新加坡-01", "德国-BGP-01【优化】", "台湾-01"],
        )

    def test_invalid_regex_falls_back_to_case_insensitive_substring(self) -> None:
        proxies = ["US-[raw]-02", "US-[RAW]-01", "JP-01"]
        matched = _match_preferred_nodes(proxies, ["[raw]"])
        self.assertEqual(matched, ["US-[RAW]-01", "US-[raw]-02"])

    def test_selected_node_fallback_and_no_match(self) -> None:
        proxies = ["JP-02", "JP-01", "SG-01"]
        payload = _make_yaml(proxies, group_name="🔰国外流量", group_type="select")

        # Empty / whitespace auto_select_node_patterns falls back to matched_preferred_nodes[0]
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(payload),
        ):
            res_fallback = fetch_and_validate_profile(
                url="https://sub.example.test/link/demo",
                preferred_group="🔰国外流量",
                preferred_node_patterns=["JP"],
                auto_select_node_patterns=["  ", ""],
            )
        self.assertEqual(res_fallback.selected_node, "JP-01")

        # Non-empty auto_select_node_patterns that matches nothing yields None (no silent fallback)
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(payload),
        ):
            res_none = fetch_and_validate_profile(
                url="https://sub.example.test/link/demo",
                preferred_group="🔰国外流量",
                preferred_node_patterns=["JP"],
                auto_select_node_patterns=["美国.*优化"],
            )
        self.assertIsNone(res_none.selected_node)

        # No preferred matches and no select patterns yields None
        with mock.patch(
            "flclash_auto_update.fetcher._http_get",
            return_value=_fake_response(payload),
        ):
            res_empty = fetch_and_validate_profile(
                url="https://sub.example.test/link/demo",
                preferred_group="🔰国外流量",
                preferred_node_patterns=["NONEXISTENT"],
                auto_select_node_patterns=[],
            )
        self.assertIsNone(res_empty.selected_node)


if __name__ == "__main__":
    unittest.main()
