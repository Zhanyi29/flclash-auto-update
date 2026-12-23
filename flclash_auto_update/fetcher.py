"""Subscription URI parsing, direct HTTP fetching, YAML validation, and node reordering."""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import yaml

from .config import redact_url

logger = logging.getLogger("flclash_auto_update")

_SUPPORTED_SCHEMES = {"clash", "flclash", "clashmeta"}
_NOTICE_PATTERN = re.compile(
    r"过期|到期|剩余流量|重置|套餐|官网|^\s*(?:expire|traffic|sync)\s*:",
    re.IGNORECASE,
)


_NATURAL_SPLIT_RE = re.compile(r"(\d+)")


@dataclass
class FetchResult:
    """Result of fetching, validating, and optionally reordering a Clash profile."""

    raw_bytes: bytes
    sha256: str
    proxy_count: int
    matched_preferred_nodes: list[str]
    reordered: bool
    selected_node: str | None = None


def extract_subscription_url_from_uri(uri: str) -> str | None:
    """Extract and decode the HTTP(S) subscription URL from a Clash import URI."""
    if not uri or not isinstance(uri, str):
        return None
    try:
        parts = urlsplit(uri.strip())
    except ValueError:
        return None

    if parts.scheme.lower() not in _SUPPORTED_SCHEMES:
        return None

    action = (parts.netloc or parts.path.lstrip("/")).strip("/").lower()
    if action != "install-config":
        return None

    query = parse_qs(parts.query, keep_blank_values=False)
    values = query.get("url")
    if not values:
        return None

    candidate = unquote(values[0]).strip()
    if candidate.startswith(("http://", "https://")):
        return candidate
    return None


def _is_https_url(url: str) -> bool:
    try:
        return urlsplit(url).scheme.lower() == "https"
    except ValueError:
        return False


def _is_ipv4_host(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
        if not host:
            return False
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False


def _is_tls_error(exc: Exception) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        msg = str(cur).lower()
        if any(token in msg for token in ("certificate", "ssl:", "tls", "cert verify")):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _is_notice_proxy(name: str) -> bool:
    return bool(_NOTICE_PATTERN.search(name))


def _http_get(
    url: str, user_agent: str, timeout: float, verify: bool
) -> httpx.Response:
    with httpx.Client(
        trust_env=False,
        follow_redirects=True,
        timeout=timeout,
        verify=verify,
    ) as client:
        return client.get(url, headers={"User-Agent": user_agent})


def _natural_sort_key(
    text: str,
) -> tuple[tuple[tuple[int, int | str], ...], str]:
    """Build a natural sort key splitting digit runs so 01..09..10 sort numerically."""
    parts = _NATURAL_SPLIT_RE.split(text)
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return (tuple(key), text)


def _match_preferred_nodes(
    proxy_names: list[str], patterns: list[str]
) -> list[str]:
    """Match proxy names by priority tier (regex, case-insensitive) with natural sorting."""
    matched: list[str] = []
    seen: set[str] = set()
    for raw_pattern in patterns:
        pat = raw_pattern.strip()
        if not pat:
            continue
        try:
            compiled: re.Pattern[str] | None = re.compile(pat, re.IGNORECASE)
        except re.error:
            compiled = None
        pat_lower = pat.lower()
        tier_matches: list[str] = []
        for name in proxy_names:
            if name in seen:
                continue
            is_match = (
                bool(compiled.search(name))
                if compiled is not None
                else pat_lower in name.lower()
            )
            if is_match:
                tier_matches.append(name)
                seen.add(name)
        tier_matches.sort(key=_natural_sort_key)
        matched.extend(tier_matches)
    return matched


def _reorder_select_group(
    data: dict[str, Any], preferred_group: str, preferred_nodes: list[str]
) -> bool:
    if not preferred_group or not preferred_nodes:
        return False

    groups = data.get("proxy-groups")
    if not isinstance(groups, list):
        return False

    changed = False
    for group in groups:
        if not isinstance(group, dict):
            continue
        if group.get("name") != preferred_group:
            continue
        if str(group.get("type", "")).lower() != "select":
            continue
        entries = group.get("proxies")
        if not isinstance(entries, list) or not entries:
            continue

        entry_set = {str(e) for e in entries}
        front = [node for node in preferred_nodes if node in entry_set]
        if not front:
            continue
        front_set = set(front)
        rest = [e for e in entries if str(e) not in front_set]
        new_entries = front + rest
        if new_entries != entries:
            group["proxies"] = new_entries
            changed = True
    return changed


def fetch_and_validate_profile(
    url: str,
    user_agent: str = "clash.meta",
    timeout: float = 20.0,
    allow_insecure_ip_tls: bool = False,
    preferred_group: str = "",
    preferred_node_patterns: list[str] | None = None,
    reorder_preferred_nodes: bool = True,
    auto_select_node_patterns: list[str] | None = None,
) -> FetchResult:
    """Download a Clash YAML profile directly, validate it, and optionally reorder nodes."""
    if not url or not url.startswith(("http://", "https://")):
        raise ValueError(f"Invalid subscription URL: {redact_url(url)}")

    redacted = redact_url(url)
    logger.info("Fetching subscription profile from %s", redacted)

    try:
        response = _http_get(url, user_agent=user_agent, timeout=timeout, verify=True)
    except httpx.HTTPError as exc:
        if _is_tls_error(exc):
            failed_url = (
                str(exc.request.url)
                if isinstance(exc, httpx.RequestError) and exc.request is not None
                else url
            )
            failed_redacted = redact_url(failed_url)
            if _is_https_url(failed_url) and _is_ipv4_host(failed_url) and allow_insecure_ip_tls:
                logger.warning(
                    "TLS verification failed for raw IPv4 host %s; retrying with verify=False "
                    "because allow_insecure_ip_tls=true.",
                    failed_redacted,
                )
                response = _http_get(
                    failed_url, user_agent=user_agent, timeout=timeout, verify=False
                )
            elif _is_ipv4_host(failed_url):
                raise RuntimeError(
                    f"TLS certificate verification failed for raw IPv4 endpoint {failed_redacted}. "
                    "If your provider uses a certificate that does not cover its IPv4 address, "
                    "you can explicitly opt in by setting \"allow_insecure_ip_tls\": true in config.json."
                ) from exc
            else:
                raise RuntimeError(
                    f"TLS certificate verification failed for {failed_redacted}: {exc}"
                ) from exc
        else:
            raise RuntimeError(f"Failed to download profile from {redacted}: {exc}") from exc

    if response.status_code != 200:
        raise RuntimeError(
            f"Subscription endpoint {redacted} returned HTTP {response.status_code}"
        )

    raw_bytes = response.content
    if not raw_bytes or not raw_bytes.strip():
        raise RuntimeError(f"Subscription endpoint {redacted} returned an empty response")

    prefix = raw_bytes[:512].lstrip().lower()
    if prefix.startswith(b"<!doctype") or prefix.startswith(b"<html"):
        raise RuntimeError(
            f"Subscription endpoint {redacted} returned HTML instead of YAML (session/auth issue?)"
        )

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"Subscription response from {redacted} is not valid UTF-8"
        ) from exc

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RuntimeError(
            f"Subscription response from {redacted} is not valid YAML: {exc}"
        ) from exc

    if not isinstance(parsed, dict):
        raise RuntimeError(f"Subscription YAML from {redacted} must be a mapping")

    proxies = parsed.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        raise RuntimeError(f"Subscription YAML from {redacted} has no 'proxies' list")

    proxy_names = [
        str(p["name"]).strip()
        for p in proxies
        if isinstance(p, dict) and p.get("name")
    ]
    real_proxy_names = [name for name in proxy_names if not _is_notice_proxy(name)]
    if len(real_proxy_names) < 3:
        raise RuntimeError(
            f"Subscription YAML from {redacted} contains only {len(real_proxy_names)} "
            "real proxy node(s) (minimum 3 required; expired/notice config rejected)."
        )

    patterns = preferred_node_patterns or []
    matched = _match_preferred_nodes(real_proxy_names, patterns)

    select_patterns = [p for p in (auto_select_node_patterns or []) if p and p.strip()]
    if select_patterns:
        select_matches = _match_preferred_nodes(real_proxy_names, select_patterns)
        selected_node: str | None = select_matches[0] if select_matches else None
    elif matched:
        selected_node = matched[0]
    else:
        selected_node = None

    reordered = False
    output_bytes = raw_bytes
    if reorder_preferred_nodes and preferred_group and matched:
        if _reorder_select_group(parsed, preferred_group, matched):
            output_bytes = yaml.safe_dump(
                parsed, allow_unicode=True, sort_keys=False
            ).encode("utf-8")
            reordered = True

    digest = hashlib.sha256(output_bytes).hexdigest()
    return FetchResult(
        raw_bytes=output_bytes,
        sha256=digest,
        proxy_count=len(real_proxy_names),
        matched_preferred_nodes=matched,
        reordered=reordered,
        selected_node=selected_node,
    )
