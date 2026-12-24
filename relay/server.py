#!/usr/bin/env python3
"""Self-hosted permanent subscription relay for Shadowrocket & Clash/FlClash.

Designed to run cleanly on a lightweight VPS (e.g. Tencent Cloud Lighthouse) with
only Python 3.10+ and `httpx` — NO headless browser / Chromium required.

Exposes permanent URLs behind a secret path prefix (`/<secret_token>/...`):
  - GET  /<token>/shadowrocket         -> 3.2 Shadowrocket subscription payload
  - GET  /<token>/shadowrocket-module  -> 3.1 Shadowrocket module payload
  - GET  /<token>/clash                -> Clash / FlClash YAML payload
  - GET  /<token>/ios                  -> Mobile one-tap import page (permanent URLs)
  - GET  /<token>/status               -> Sanitized JSON health & cookie-expiry status
  - POST /<token>/cookie[?verify=1]    -> Update upstream session cookies from PC

Security & privacy:
  - Constant-time path token check (`hmac.compare_digest`), 404 on mismatch.
  - Never logs raw cookies, upstream subscription URLs, or `secret_token`.
  - Refuses to start if `secret_token` is missing, shorter than 16 chars, or placeholder.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import html
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger("flclash_relay")

_SR_UA = "Shadowrocket/2288 CFNetwork/1496.0.7 Darwin/23.5.0"
_CLASH_UA = "clash.meta"
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_TARGETS: dict[str, tuple[str, str]] = {
    "shadowrocket": ("shadowrocket", _SR_UA),
    "shadowrocket-module": ("shadowrocket_module", _SR_UA),
    "clash": ("clash", _CLASH_UA),
}

_PASS_THROUGH_HEADERS = (
    "Content-Type",
    "Subscription-Userinfo",
    "Profile-Update-Interval",
    "Content-Disposition",
)

_INPUT_TAG_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_ATTR_ID_RE = re.compile(r'\bid\s*=\s*(["\'])([^"\']*)\1', re.IGNORECASE)
_ATTR_VALUE_RE = re.compile(r'\bvalue\s*=\s*(["\'])([^"\']*)\1', re.IGNORECASE)
_IMPORT_SUBLINK_RE = re.compile(
    r"function\s+importSublink\b[\s\S]{0,600}?(https?://[^'\"\s]+)",
    re.IGNORECASE,
)
_ERROR_HTML_MARKERS = ("<!doctype", "<html", "发生错误", "404 错误", "页面不存在")
_CHALLENGE_MARKERS = ("cf-turnstile", "challenges.cloudflare.com")
_PLACEHOLDER_PREFIXES = ("replace_", "change_me", "your_", "example")
_DEFAULT_PREFERRED_PATTERNS = [
    "美国.*优化",
    "Pro.*日本",
    "Pro.*香港.*(?:家庭宽带|家宽)",
    "香港.*(?:家庭宽带|家宽)",
]
_DIGIT_RE = re.compile(r"(\d+)")


def _decode_b64_text(raw: str) -> str | None:
    """Decode standard or URL-safe Base64 text with automatic padding."""
    cleaned = "".join(raw.strip().split())
    if not cleaned:
        return None
    pad = (-len(cleaned)) % 4
    padded = cleaned + ("=" * pad)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            data = decoder(padded.encode("ascii"))
            return data.decode("utf-8")
        except Exception:
            continue
    return None


def _natural_sort_key(text: str) -> tuple[list[tuple[int, int | str]], str]:
    """Build a sort key that compares embedded numbers numerically (01 < 02 < 10)."""
    parts: list[tuple[int, int | str]] = []
    for chunk in _DIGIT_RE.split(text):
        if not chunk:
            continue
        if chunk.isdigit():
            parts.append((0, int(chunk)))
        else:
            parts.append((1, chunk.casefold()))
    return parts, text


def extract_uri_node_name(uri: str) -> str:
    """Extract the human-readable node name from common proxy share URIs."""
    stripped = uri.strip()
    if "://" not in stripped:
        return ""
    scheme, rest = stripped.split("://", 1)
    scheme_low = scheme.lower()

    if scheme_low == "vmess":
        main_part = rest.split("#", 1)[0]
        if "?" in main_part:
            query_part = main_part.split("?", 1)[1]
            for key, val in parse_qsl(query_part, keep_blank_values=True):
                if key.lower() == "remarks" and val:
                    return unquote(val).strip()
        decoded = _decode_b64_text(main_part)
        if decoded:
            try:
                obj = json.loads(decoded)
                if isinstance(obj, dict):
                    return str(obj.get("ps") or "").strip()
            except json.JSONDecodeError:
                pass
        if "#" in rest:
            return unquote(rest.split("#", 1)[1]).strip()
        return ""

    if scheme_low == "ssr":
        decoded = _decode_b64_text(rest.split("#", 1)[0])
        if decoded and "/?" in decoded:
            query_part = decoded.split("/?", 1)[1]
            for key, val in parse_qsl(query_part, keep_blank_values=True):
                if key.lower() == "remarks" and val:
                    rem = _decode_b64_text(val)
                    if rem is not None:
                        return rem.strip()
        if "#" in rest:
            return unquote(rest.split("#", 1)[1]).strip()
        return ""

    if "#" in rest:
        return unquote(rest.split("#", 1)[1]).strip()
    return ""


def reorder_shadowrocket_subscription(
    raw_body: bytes,
    patterns: list[str],
    *,
    reorder_enabled: bool = True,
    cookie_hours_remaining: float | None = None,
    cookie_valid: bool | None = None,
    warn_hours: float = 24.0,
) -> bytes:
    """Reorder Base64 Shadowrocket URI lines by regex priority tiers and add expiry alert."""
    try:
        raw_text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return raw_body

    decoded = _decode_b64_text(raw_text)
    if decoded is None:
        return raw_body

    lines = [line.strip() for line in decoded.splitlines() if line.strip()]
    if not any("://" in line for line in lines):
        return raw_body

    meta_lines = [line for line in lines if "://" not in line]
    node_lines = [line for line in lines if "://" in line]

    if reorder_enabled and patterns:
        entries = [(idx, line, extract_uri_node_name(line)) for idx, line in enumerate(node_lines)]
        used_indices: set[int] = set()
        reordered_lines: list[str] = []

        for raw_pat in patterns:
            pat = str(raw_pat).strip()
            if not pat:
                continue
            compiled: re.Pattern[str] | None = None
            try:
                compiled = re.compile(pat, re.IGNORECASE)
            except re.error:
                compiled = None

            tier_hits: list[tuple[int, str, str]] = []
            for idx, line, name in entries:
                if idx in used_indices or not name:
                    continue
                matched = bool(compiled.search(name)) if compiled is not None else (pat.casefold() in name.casefold())
                if matched:
                    tier_hits.append((idx, line, name))

            tier_hits.sort(key=lambda item: _natural_sort_key(item[2]))
            for idx, line, _ in tier_hits:
                used_indices.add(idx)
                reordered_lines.append(line)

        for idx, line, _ in entries:
            if idx not in used_indices:
                reordered_lines.append(line)
        node_lines = reordered_lines

    warn_label: str | None = None
    if warn_hours > 0:
        if cookie_valid is False or (
            cookie_hours_remaining is not None and cookie_hours_remaining <= 0
        ):
            warn_label = "⚠️ 云端Cookie已过期-请电脑按10续期"
        elif cookie_hours_remaining is not None and cookie_hours_remaining <= warn_hours:
            hrs = max(0, int(cookie_hours_remaining))
            warn_label = f"⚠️ 云端Cookie剩{hrs}h-请电脑按10续期"

    if warn_label:
        notice_uri = f"ss://YWVzLTI1Ni1nY206bm9uZQ@127.0.0.1:1#{quote(warn_label, safe='')}"
        node_lines.insert(0, notice_uri)

    encoded = base64.b64encode("\n".join(meta_lines + node_lines).encode("utf-8")) + b"\n"
    return encoded


class RelayError(RuntimeError):
    """Base error for relay fetch operations."""


class CookieExpiredError(RelayError):
    """Raised when the upstream panel redirects to login or requires Turnstile."""


def _atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and os.name == "posix":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _replace_via_param(url: str, via_value: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("Invalid upstream URL.")
    params = parse_qsl(parts.query, keep_blank_values=True)
    out: list[tuple[str, str]] = []
    replaced = False
    for k, v in params:
        if k.lower() == "via":
            if not replaced:
                out.append((k, via_value))
                replaced = True
        else:
            out.append((k, v))
    if not replaced:
        out.append(("via", via_value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(out), parts.fragment))


def _is_ipv4_https(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return False
    try:
        return ip_address(parts.hostname).version == 4
    except ValueError:
        return False


def _looks_like_html_error(body: bytes, content_type: str) -> bool:
    ct = (content_type or "").lower()
    head = body[:2048].decode("utf-8", errors="ignore").lower()
    if "text/html" in ct:
        return True
    return any(marker in head for marker in _ERROR_HTML_MARKERS)


def extract_tutorial_links(html_text: str) -> tuple[str | None, str | None]:
    """Extract `(module_url, sub_url)` from a tutorial page HTML document."""
    mod_url: str | None = None
    sub_url: str | None = None

    for tag_match in _INPUT_TAG_RE.finditer(html_text):
        tag = tag_match.group(0)
        id_m = _ATTR_ID_RE.search(tag)
        if not id_m:
            continue
        el_id = id_m.group(2).strip()
        if el_id not in ("moduleLinkValue", "sublinkValue"):
            continue
        val_m = _ATTR_VALUE_RE.search(tag)
        if not val_m:
            continue
        value = html.unescape(val_m.group(2)).strip()
        if not value.lower().startswith(("http://", "https://")):
            continue
        if el_id == "moduleLinkValue":
            mod_url = value
        elif el_id == "sublinkValue":
            sub_url = value

    if not mod_url or not sub_url:
        m = _IMPORT_SUBLINK_RE.search(html_text)
        if m:
            base = html.unescape(m.group(1)).strip()
            if not mod_url:
                mod_url = _replace_via_param(base, "shadowrocket_module")
            if not sub_url:
                sub_url = _replace_via_param(base, "shadowrocket")

    return mod_url, sub_url


def _is_login_or_challenge(response: httpx.Response) -> tuple[bool, str]:
    path = response.url.path.lower()
    if any(marker in path for marker in ("/auth/login", "/login", "/signin")):
        return True, f"redirected to login ({path})"
    low = response.text.lower()
    for marker in _CHALLENGE_MARKERS:
        if marker in low:
            return True, f"challenge detected ({marker})"
    return False, ""


@dataclass
class RelayConfig:
    host: str = "0.0.0.0"
    port: int = 18923
    secret_token: str = ""
    tutorial_url: str = ""
    public_base_url: str = ""
    cache_ttl_seconds: int = 600
    upstream_proxy: str = ""
    allow_insecure_ip_tls: bool = False
    state_dir: Path = Path("relay_state")
    preferred_node_patterns: list[str] | None = None
    reorder_shadowrocket_nodes: bool = True
    cookie_warn_hours: float = 24.0

    def __post_init__(self) -> None:
        if self.preferred_node_patterns is None:
            self.preferred_node_patterns = list(_DEFAULT_PREFERRED_PATTERNS)


def _validate_secret_token(token: str) -> str:
    cleaned = token.strip()
    if len(cleaned) < 16:
        raise ValueError("relay secret_token must be at least 16 characters.")
    low = cleaned.lower()
    if any(low.startswith(p) for p in _PLACEHOLDER_PREFIXES):
        raise ValueError("relay secret_token must not be a placeholder value.")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", cleaned):
        raise ValueError("relay secret_token may only contain URL-safe characters.")
    return cleaned


def load_relay_config(config_path: Path | None = None) -> RelayConfig:
    """Load RelayConfig from JSON file plus RELAY_* environment variable overrides."""
    data: dict[str, Any] = {}
    if config_path is not None:
        if not config_path.is_file():
            raise FileNotFoundError(f"Relay config file not found: {config_path}")
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("Relay config must be a JSON object.")
        data = loaded
    else:
        default_cfg = Path(__file__).resolve().parent / "relay_config.json"
        if default_cfg.is_file():
            loaded = json.loads(default_cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded

    def _env_or(key: str, json_key: str, default: Any) -> Any:
        val = os.environ.get(key)
        if val is not None and val.strip() != "":
            return val.strip()
        return data.get(json_key, default)

    secret_token = _validate_secret_token(str(_env_or("RELAY_SECRET_TOKEN", "secret_token", "")))
    tutorial_url = str(_env_or("RELAY_TUTORIAL_URL", "tutorial_url", "")).strip()
    if not tutorial_url:
        raise ValueError("relay tutorial_url is required.")
    parsed_tut = urlsplit(tutorial_url)
    if parsed_tut.scheme.lower() not in ("http", "https") or not parsed_tut.netloc:
        raise ValueError("relay tutorial_url must be a valid http(s) URL.")

    raw_state = str(_env_or("RELAY_STATE_DIR", "state_dir", "relay_state")).strip()
    state_dir = Path(raw_state)
    if not state_dir.is_absolute() and config_path is not None:
        state_dir = (config_path.resolve().parent / state_dir).resolve()
    elif not state_dir.is_absolute():
        state_dir = (Path(__file__).resolve().parent / state_dir).resolve()

    raw_insecure = _env_or("RELAY_ALLOW_INSECURE_IP_TLS", "allow_insecure_ip_tls", False)
    if isinstance(raw_insecure, str):
        allow_insecure = raw_insecure.lower() in ("1", "true", "yes", "on")
    else:
        allow_insecure = bool(raw_insecure)

    raw_patterns = data.get("preferred_node_patterns")
    if isinstance(raw_patterns, list):
        preferred_node_patterns = [str(p) for p in raw_patterns if str(p).strip()]
    else:
        preferred_node_patterns = list(_DEFAULT_PREFERRED_PATTERNS)

    raw_reorder = data.get("reorder_shadowrocket_nodes", True)
    reorder_enabled = bool(raw_reorder) if not isinstance(raw_reorder, str) else raw_reorder.lower() in ("1", "true", "yes", "on")

    return RelayConfig(
        host=str(_env_or("RELAY_HOST", "host", "0.0.0.0")).strip(),
        port=int(_env_or("RELAY_PORT", "port", 18923)),
        secret_token=secret_token,
        tutorial_url=tutorial_url,
        public_base_url=str(_env_or("RELAY_PUBLIC_BASE_URL", "public_base_url", "")).strip().rstrip("/"),
        cache_ttl_seconds=max(30, int(_env_or("RELAY_CACHE_TTL", "cache_ttl_seconds", 600))),
        upstream_proxy=str(_env_or("RELAY_UPSTREAM_PROXY", "upstream_proxy", "")).strip(),
        allow_insecure_ip_tls=allow_insecure,
        state_dir=state_dir,
        preferred_node_patterns=preferred_node_patterns,
        reorder_shadowrocket_nodes=reorder_enabled,
        cookie_warn_hours=max(0.0, float(data.get("cookie_warn_hours", 24.0))),
    )


class CookieStore:
    """Thread-safe persistent store for upstream panel session cookies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cookies: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            if not self.path.is_file():
                self._cookies = {}
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._cookies = {
                        str(k): str(v) for k, v in raw.items() if str(k).strip()
                    }
            except (OSError, json.JSONDecodeError):
                self._cookies = {}

    def _save_locked(self) -> None:
        payload = json.dumps(self._cookies, ensure_ascii=False, indent=2).encode("utf-8")
        _atomic_write_bytes(self.path, payload, mode=0o600)

    def replace_from_list(self, cookies: list[dict[str, Any]]) -> int:
        parsed: dict[str, str] = {}
        for item in cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") if item.get("value") is not None else "")
            if name:
                parsed[name] = value
        with self._lock:
            self._cookies = parsed
            self._save_locked()
            return len(self._cookies)

    def replace_from_header(self, cookie_header: str) -> int:
        parsed: dict[str, str] = {}
        for part in cookie_header.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                parsed[name] = value.strip()
        with self._lock:
            self._cookies = parsed
            self._save_locked()
            return len(self._cookies)

    def merge_from_response(self, response: httpx.Response) -> bool:
        updated = False
        with self._lock:
            for name, value in response.cookies.items():
                if name and value != self._cookies.get(name):
                    self._cookies[name] = value
                    updated = True
            if updated:
                self._save_locked()
        return updated

    def header_value(self) -> str:
        with self._lock:
            return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def has_cookies(self) -> bool:
        with self._lock:
            return bool(self._cookies)

    def expiry_info(self) -> tuple[str | None, float | None]:
        with self._lock:
            raw_exp = self._cookies.get("expire_in", "").strip()
        if not raw_exp:
            return None, None
        try:
            ts = int(float(raw_exp))
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            hours = (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
            return dt.isoformat(), round(hours, 2)
        except (ValueError, OSError, OverflowError):
            return None, None


class RelayEngine:
    """Fetches, caches, and auto-heals upstream subscriptions and modules."""

    def __init__(self, cfg: RelayConfig) -> None:
        self.cfg = cfg
        self.cookie_store = CookieStore(cfg.state_dir / "cookies.json")
        self._meta_path = cfg.state_dir / "state.json"
        self._cache_dir = cfg.state_dir / "cache"
        self._meta_lock = threading.Lock()
        self._target_locks = {name: threading.Lock() for name in _TARGETS}
        self._cookie_valid: bool | None = None
        self._last_error: str = ""
        self._state: dict[str, Any] = self._load_meta()

    def _load_meta(self) -> dict[str, Any]:
        if not self._meta_path.is_file():
            return {}
        try:
            raw = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_meta(self) -> None:
        with self._meta_lock:
            payload = json.dumps(self._state, ensure_ascii=False, indent=2).encode("utf-8")
            _atomic_write_bytes(self._meta_path, payload, mode=0o600)

    def _make_client(self, *, verify: bool = True, timeout: float = 20.0) -> httpx.Client:
        kwargs: dict[str, Any] = {
            "trust_env": False,
            "follow_redirects": True,
            "timeout": timeout,
            "verify": verify,
        }
        if self.cfg.upstream_proxy:
            kwargs["proxy"] = self.cfg.upstream_proxy
        return httpx.Client(**kwargs)

    def _http_get_upstream(self, url: str, user_agent: str) -> httpx.Response:
        headers = {"User-Agent": user_agent}
        try:
            with self._make_client(verify=True) as client:
                return client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            err_text = str(exc).lower()
            is_tls = "ssl" in err_text or "certificate" in err_text or "tls" in err_text
            if is_tls and self.cfg.allow_insecure_ip_tls and _is_ipv4_https(url):
                logger.warning("Retrying raw IPv4 upstream with verify=False (allow_insecure_ip_tls=true).")
                with self._make_client(verify=False) as client:
                    return client.get(url, headers=headers)
            raise

    def _read_cache(self, target: str) -> tuple[bytes, dict[str, str], float] | None:
        meta_path = self._cache_dir / f"{target}.json"
        body_path = self._cache_dir / f"{target}.body"
        if not meta_path.is_file() or not body_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            headers = {str(k): str(v) for k, v in (meta.get("headers") or {}).items()}
            fetched_at = float(meta.get("fetched_at", 0.0))
            body = body_path.read_bytes()
            return body, headers, fetched_at
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    def _write_cache(self, target: str, body: bytes, headers: dict[str, str]) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(self._cache_dir / f"{target}.body", body, mode=0o600)
        meta = json.dumps(
            {"headers": headers, "fetched_at": time.time(), "size": len(body)},
            ensure_ascii=False,
        ).encode("utf-8")
        _atomic_write_bytes(self._cache_dir / f"{target}.json", meta, mode=0o600)

    def _extract_headers(self, response: httpx.Response) -> dict[str, str]:
        out: dict[str, str] = {}
        for name in _PASS_THROUGH_HEADERS:
            val = response.headers.get(name)
            if val:
                out[name] = val
        if "Content-Type" not in out:
            out["Content-Type"] = "text/plain; charset=utf-8"
        return out

    def refresh_upstream_urls(self) -> tuple[str, str]:
        """Fetch the tutorial page using stored cookies and update cached upstream URLs."""
        if not self.cookie_store.has_cookies():
            self._cookie_valid = False
            self._last_error = "No cookies configured yet."
            raise CookieExpiredError(self._last_error)

        headers = {
            "Cookie": self.cookie_store.header_value(),
            "User-Agent": _BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        try:
            with self._make_client(verify=True, timeout=25.0) as client:
                response = client.get(self.cfg.tutorial_url, headers=headers)
        except httpx.HTTPError as exc:
            self._last_error = f"Tutorial fetch error: {type(exc).__name__}"
            raise RelayError(self._last_error) from exc

        self.cookie_store.merge_from_response(response)
        blocked, reason = _is_login_or_challenge(response)
        if blocked:
            self._cookie_valid = False
            self._last_error = reason
            raise CookieExpiredError(reason)

        if response.status_code != 200:
            self._last_error = f"Tutorial page returned HTTP {response.status_code}"
            raise RelayError(self._last_error)

        mod_url, sub_url = extract_tutorial_links(response.text)
        if not mod_url or not sub_url:
            self._cookie_valid = False
            self._last_error = "Tutorial page did not contain subscription links (session likely expired)."
            raise CookieExpiredError(self._last_error)

        self._cookie_valid = True
        self._last_error = ""
        with self._meta_lock:
            self._state["shadowrocket_module_url"] = mod_url
            self._state["shadowrocket_url"] = sub_url
            self._state["clash_url"] = _replace_via_param(sub_url, "clash")
            self._state["urls_refreshed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._save_meta()
        return mod_url, sub_url

    def _get_cached_url(self, target: str) -> str | None:
        key_map = {
            "shadowrocket": "shadowrocket_url",
            "shadowrocket-module": "shadowrocket_module_url",
            "clash": "clash_url",
        }
        with self._meta_lock:
            val = self._state.get(key_map[target])
        return str(val).strip() if isinstance(val, str) and val.strip() else None

    def _fetch_valid_target(self, url: str, user_agent: str) -> tuple[bytes, dict[str, str]] | None:
        try:
            resp = self._http_get_upstream(url, user_agent)
        except httpx.HTTPError as exc:
            logger.warning("Upstream fetch failed: %s", type(exc).__name__)
            return None
        if resp.status_code != 200 or not resp.content:
            return None
        if _looks_like_html_error(resp.content, resp.headers.get("content-type", "")):
            return None
        return resp.content, self._extract_headers(resp)

    def fetch_target(
        self,
        target: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[bytes, dict[str, str], str]:
        """Return `(body_bytes, headers, cache_state)` for target."""
        if target not in _TARGETS:
            raise ValueError(f"Unknown target: {target}")
        _, user_agent = _TARGETS[target]

        with self._target_locks[target]:
            cached = self._read_cache(target)
            if cached is not None and not force_refresh:
                body, headers, fetched_at = cached
                if (time.time() - fetched_at) < self.cfg.cache_ttl_seconds:
                    return body, headers, "hit"

            # Step 1: try last known upstream URL first (fast, avoids hitting tutorial page).
            cached_url = self._get_cached_url(target)
            if cached_url:
                result = self._fetch_valid_target(cached_url, user_agent)
                if result is not None:
                    body, headers = result
                    self._write_cache(target, body, headers)
                    return body, headers, "miss"
                logger.info("Cached upstream URL for %s became invalid; refreshing from tutorial page.", target)

            # Step 2: refresh upstream URLs from tutorial page using cookies.
            try:
                self.refresh_upstream_urls()
            except RelayError as exc:
                if cached is not None:
                    body, headers, _ = cached
                    return body, headers, "stale"
                raise exc

            fresh_url = self._get_cached_url(target)
            if not fresh_url:
                if cached is not None:
                    body, headers, _ = cached
                    return body, headers, "stale"
                raise RelayError(f"Failed to resolve fresh URL for target {target}.")

            result = self._fetch_valid_target(fresh_url, user_agent)
            if result is None:
                self._last_error = f"Fresh upstream URL for {target} failed validation."
                if cached is not None:
                    body, headers, _ = cached
                    return body, headers, "stale"
                raise RelayError(self._last_error)

            body, headers = result
            self._write_cache(target, body, headers)
            return body, headers, "refreshed"

    def status_dict(self) -> dict[str, Any]:
        exp_iso, exp_hours = self.cookie_store.expiry_info()
        cached_targets = [
            t for t in _TARGETS if (self._cache_dir / f"{t}.body").is_file()
        ]
        return {
            "ok": bool(self._cookie_valid is not False and self.cookie_store.has_cookies()),
            "has_cookies": self.cookie_store.has_cookies(),
            "cookie_valid": self._cookie_valid,
            "cookie_expires_at": exp_iso,
            "cookie_hours_remaining": exp_hours,
            "cached_targets": cached_targets,
            "urls_refreshed_at": self._state.get("urls_refreshed_at"),
            "last_error": self._last_error or None,
        }


def _render_ios_page(base_url: str, token: str, status: dict[str, Any]) -> str:
    prefix = f"{base_url.rstrip('/')}/{token}"
    mod_url = f"{prefix}/shadowrocket-module"
    sub_url = f"{prefix}/shadowrocket"
    step31 = "shadowrocket://install?module=" + quote(mod_url, safe="")
    step32 = "sub://" + base64.b64encode(sub_url.encode("utf-8")).decode("ascii")

    exp_hours = status.get("cookie_hours_remaining")
    if exp_hours is None:
        cookie_note = "Cookie 有效期：未知（请从电脑同步一次）"
    elif exp_hours <= 0:
        cookie_note = "⚠️ Cookie 已过期，请在电脑运行 --sync-relay-cookie 更新"
    else:
        cookie_note = f"Cookie 剩余有效期：约 {exp_hours:.1f} 小时"

    esc_31 = html.escape(step31, quote=True)
    esc_32 = html.escape(step32, quote=True)
    esc_mod = html.escape(mod_url)
    esc_sub = html.escape(sub_url)
    esc_note = html.escape(cookie_note)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <meta name="referrer" content="no-referrer">
  <title>Shadowrocket 永久订阅导入</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", sans-serif;
      background: #0f172a;
      color: #f8fafc;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }}
    .card {{
      width: 100%;
      max-width: 440px;
      background: #1e293b;
      border-radius: 20px;
      padding: 24px 20px;
      box-shadow: 0 20px 45px rgba(0, 0, 0, 0.45);
    }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    .desc {{ margin: 0 0 18px; font-size: 14px; color: #94a3b8; line-height: 1.5; }}
    .btn {{
      display: block;
      width: 100%;
      text-align: center;
      text-decoration: none;
      color: #fff;
      font-size: 17px;
      font-weight: 600;
      padding: 15px 14px;
      border-radius: 14px;
      margin-bottom: 12px;
    }}
    .b0 {{ background: #475569; }}
    .b1 {{ background: #0ea5e9; }}
    .b2 {{ background: #22c55e; }}
    .meta {{
      margin-top: 14px;
      padding: 12px;
      border-radius: 10px;
      background: #0f172a;
      font-size: 12px;
      color: #cbd5e1;
      word-break: break-all;
      line-height: 1.5;
    }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Shadowrocket 永久订阅导入</h1>
    <p class="desc">只需导入一次！之后打开小火箭自动刷新，服务端会自动追踪最新上游链接。</p>
    <a class="btn b0" href="shadowrocket://disconnect">0. 先断开旧代理</a>
    <a class="btn b1" href="{esc_31}">3.1 一键导入永久模块</a>
    <a class="btn b2" href="{esc_32}">3.2 一键导入永久订阅</a>
    <div class="meta">
      <div>{esc_note}</div>
      <div>模块地址：{esc_mod}</div>
      <div>订阅地址：{esc_sub}</div>
    </div>
  </main>
</body>
</html>
"""


def _derive_base_url(handler: BaseHTTPRequestHandler, cfg: RelayConfig) -> str:
    if cfg.public_base_url:
        return cfg.public_base_url
    proto = handler.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http"
    host = handler.headers.get("Host", "").strip() or f"127.0.0.1:{cfg.port}"
    return f"{proto}://{host}"


def create_relay_server(cfg: RelayConfig, engine: RelayEngine | None = None) -> tuple[ThreadingHTTPServer, RelayEngine]:
    """Create a configured ThreadingHTTPServer bound to `(cfg.host, cfg.port)`."""
    active_engine = engine if engine is not None else RelayEngine(cfg)
    expected_token = cfg.secret_token

    class RelayHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_404(self) -> None:
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "9")
            self.end_headers()
            self.wfile.write(b"Not Found")

        def _split_route(self) -> str | None:
            path = urlsplit(self.path).path.lstrip("/")
            if "/" not in path:
                return None
            tok, rest = path.split("/", 1)
            if not hmac.compare_digest(tok.encode("utf-8"), expected_token.encode("utf-8")):
                return None
            return rest.strip("/")

        def do_GET(self) -> None:  # noqa: N802
            route = self._split_route()
            if route is None:
                self._send_404()
                return

            qs = dict(parse_qsl(urlsplit(self.path).query))
            force_refresh = qs.get("refresh") in ("1", "true", "yes")

            if route == "status":
                self._send_json(200, active_engine.status_dict())
                return

            if route == "ios":
                base_url = _derive_base_url(self, cfg)
                body = _render_ios_page(
                    base_url, expected_token, active_engine.status_dict()
                ).encode("utf-8")
                if route == "shadowrocket":
                    status = active_engine.status_dict()
                    body = reorder_shadowrocket_subscription(
                        body,
                        cfg.preferred_node_patterns or [],
                        reorder_enabled=cfg.reorder_shadowrocket_nodes,
                        cookie_hours_remaining=status.get("cookie_hours_remaining"),
                        cookie_valid=status.get("cookie_valid"),
                        warn_hours=cfg.cookie_warn_hours,
                    )

                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if route in _TARGETS:
                try:
                    body, headers, cache_state = active_engine.fetch_target(
                        route, force_refresh=force_refresh
                    )
                except CookieExpiredError as exc:
                    self._send_json(
                        503,
                        {
                            "ok": False,
                            "error": "cookie_expired",
                            "message": str(exc),
                        },
                    )
                    return
                except RelayError as exc:
                    self._send_json(502, {"ok": False, "error": str(exc)})
                    return

                if route == "shadowrocket":
                    status = active_engine.status_dict()
                    body = reorder_shadowrocket_subscription(
                        body,
                        cfg.preferred_node_patterns or [],
                        reorder_enabled=cfg.reorder_shadowrocket_nodes,
                        cookie_hours_remaining=status.get("cookie_hours_remaining"),
                        cookie_valid=status.get("cookie_valid"),
                        warn_hours=cfg.cookie_warn_hours,
                    )

                self.send_response(200)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Relay-Cache", cache_state)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self._send_404()

        def do_POST(self) -> None:  # noqa: N802
            route = self._split_route()
            if route != "cookie":
                self._send_404()
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length <= 0 or length > 262_144:
                self._send_json(400, {"ok": False, "error": "Invalid payload size"})
                return

            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                return

            if not isinstance(data, dict):
                self._send_json(400, {"ok": False, "error": "JSON body must be an object"})
                return

            if isinstance(data.get("cookies"), list):
                count = active_engine.cookie_store.replace_from_list(data["cookies"])
            elif isinstance(data.get("cookie_header"), str):
                count = active_engine.cookie_store.replace_from_header(data["cookie_header"])
            else:
                self._send_json(
                    400, {"ok": False, "error": "Provide 'cookies' list or 'cookie_header' string"}
                )
                return

            active_engine._cookie_valid = None
            active_engine._last_error = ""

            qs = dict(parse_qsl(urlsplit(self.path).query))
            if qs.get("verify") in ("1", "true", "yes"):
                try:
                    active_engine.refresh_upstream_urls()
                except RelayError as exc:
                    status = active_engine.status_dict()
                    status["cookies_saved"] = count
                    status["verify_error"] = str(exc)
                    self._send_json(200, status)
                    return

            status = active_engine.status_dict()
            status["cookies_saved"] = count
            self._send_json(200, status)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            # Never log raw paths containing the secret token.
            return

    server = ThreadingHTTPServer((cfg.host, cfg.port), RelayHandler)
    return server, active_engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Permanent self-hosted subscription relay for Shadowrocket & Clash."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to relay_config.json (default: relay/relay_config.json).",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    cfg = load_relay_config(args.config)
    server, _ = create_relay_server(cfg)
    logger.info("Relay listening on %s:%d (state_dir=%s)", cfg.host, cfg.port, cfg.state_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down relay server.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
