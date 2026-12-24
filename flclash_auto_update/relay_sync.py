"""Sync upstream session cookies from the isolated PC browser profile to a self-hosted relay."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .browser_auth import (
    _channel_profile_dir,
    _find_native_browser,
    _import_sync_playwright,
    _launch_persistent_context,
    setup_login_session,
)
from .config import AppConfig, redact_url

logger = logging.getLogger("flclash_auto_update")

_MIN_REMAINING_HOURS = 12.0


def get_cookie_hours_remaining(cookies: list[dict[str, Any]]) -> float | None:
    """Return remaining lifetime in hours parsed from the `expire_in` cookie."""
    for cookie in cookies:
        if str(cookie.get("name") or "").strip() == "expire_in":
            raw_val = str(cookie.get("value") or "").strip()
            try:
                ts = int(float(raw_val))
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                return (dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
            except (ValueError, OSError, OverflowError):
                return None
    return None


def extract_cookies_from_browser_profile(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str = "auto",
) -> list[dict[str, str]]:
    """Read cookies for `tutorial_url` headlessly from the matching isolated browser profile."""
    native = _find_native_browser(browser_channel)
    if native is not None:
        channel, _ = native
        effective_profile = _channel_profile_dir(profile_dir, channel)
        effective_channel = channel
    else:
        effective_profile = profile_dir
        effective_channel = browser_channel

    sync_playwright = _import_sync_playwright()
    with sync_playwright() as p:
        context = _launch_persistent_context(
            p,
            profile_dir=effective_profile,
            headless=True,
            browser_channel=effective_channel,
        )
        try:
            raw_cookies = context.cookies(tutorial_url)
        finally:
            try:
                context.close()
            except Exception:
                pass

    cleaned: list[dict[str, str]] = []
    for item in raw_cookies or []:
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") if item.get("value") is not None else "")
        if name:
            cleaned.append({"name": name, "value": value})
    return cleaned


def push_cookies_to_relay(
    relay_url: str,
    secret_token: str,
    cookies: list[dict[str, Any]],
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """POST session cookies to `<relay_url>/<secret_token>/cookie?verify=1`."""
    base = relay_url.strip().rstrip("/")
    token = secret_token.strip()
    if not base.lower().startswith(("http://", "https://")):
        raise ValueError("relay_url must start with http:// or https://")
    if len(token) < 16:
        raise ValueError("relay_secret_token must be at least 16 characters.")

    endpoint = f"{base}/{token}/cookie?verify=1"
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        resp = client.post(endpoint, json={"cookies": cookies})
    if resp.status_code != 200:
        raise RuntimeError(f"Relay returned HTTP {resp.status_code} when syncing cookies.")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("Relay returned non-object JSON status.")
    return data


def sync_relay_cookie(
    cfg: AppConfig,
    logger_obj: logging.Logger | None = None,
    *,
    force_login: bool = False,
) -> int:
    """Extract session cookies from PC browser profile and push them to the cloud relay."""
    log = logger_obj or logger
    if not cfg.relay_url.strip() or not cfg.relay_secret_token.strip():
        msg = "请先在 config.json 中填写 relay_url 和 relay_secret_token。"
        log.error(msg)
        print(f"[ERROR] {msg}")
        return 1
    if not cfg.tutorial_url.strip():
        msg = "请先在 config.json 中填写 tutorial_url。"
        log.error(msg)
        print(f"[ERROR] {msg}")
        return 1

    cookies: list[dict[str, str]] = []
    if not force_login:
        try:
            cookies = extract_cookies_from_browser_profile(
                cfg.tutorial_url,
                cfg.browser_profile_dir,
                browser_channel=cfg.browser_channel,
            )
        except Exception as exc:
            log.warning("Could not read cookies headlessly: %s", exc)

    hours_left = get_cookie_hours_remaining(cookies)
    need_login = (
        force_login
        or not cookies
        or (hours_left is not None and hours_left < _MIN_REMAINING_HOURS)
    )

    if need_login:
        reason = "手动强制重新登录" if force_login else (
            "未检测到已保存 Cookie" if not cookies else f"Cookie 剩余仅 {hours_left:.1f} 小时"
        )
        print(f"[提示] {reason}，正在打开原版浏览器完成登录（完成后关闭窗口即可）...")
        log.info("Launching native browser login before relay cookie sync (%s).", reason)
        try:
            setup_login_session(
                cfg.tutorial_url,
                cfg.browser_profile_dir,
                browser_channel=cfg.browser_channel,
                wait_seconds=max(cfg.login_wait_seconds, 300),
            )
        except Exception as exc:
            log.warning("setup_login_session warning during cookie sync: %s", exc)

        try:
            cookies = extract_cookies_from_browser_profile(
                cfg.tutorial_url,
                cfg.browser_profile_dir,
                browser_channel=cfg.browser_channel,
            )
        except Exception as exc:
            log.error("Failed to extract cookies after login: %s", exc)
            print(f"[ERROR] 登录后读取 Cookie 失败：{exc}")
            return 1

    if not cookies:
        print("[ERROR] 未能读取到有效登录 Cookie，请确认已完成登录并勾选“记住我”。")
        return 1

    log.info(
        "Pushing %d cookie(s) to relay (%s) for %s",
        len(cookies),
        redact_url(cfg.relay_url),
        redact_url(cfg.tutorial_url),
    )
    try:
        status = push_cookies_to_relay(
            cfg.relay_url,
            cfg.relay_secret_token,
            cookies,
        )
    except Exception as exc:
        log.error("Failed to push cookies to relay: %s", exc)
        print(f"[ERROR] 同步 Cookie 到轻量云失败：{exc}")
        return 1

    verify_err = status.get("verify_error")
    rem = status.get("cookie_hours_remaining")
    rem_text = f"约 {rem:.1f} 小时" if isinstance(rem, (int, float)) else "未知"
    if verify_err:
        print(f"[警告] Cookie 已上传，但云端校验教程页失败：{verify_err}")
        log.warning("Relay cookie uploaded with verify_error: %s", verify_err)
        return 1

    print(f"[完成] Cookie 已同步到轻量云并校验通过！（剩余有效期：{rem_text}）")
    log.info("Relay cookie sync succeeded (ok=%s, hours_remaining=%s).", status.get("ok"), rem)
    return 0
