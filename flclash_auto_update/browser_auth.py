"""Browser-based subscription URL extraction using an isolated browser profile.

Never attempts to solve, click through, or bypass CAPTCHAs, Cloudflare Turnstile,
or any anti-bot challenge. For manual login, launches the user's genuine
unmodified Microsoft Edge or Google Chrome executable with an isolated
``--user-data-dir`` (no Playwright automation flags) so human verification works
normally; once the user closes that window, Playwright reads the session using
the matching browser channel to extract the subscription URL.
"""

from __future__ import annotations

import html
import ipaddress
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import redact_url
from .fetcher import extract_subscription_url_from_uri
from .notifier import notify

logger = logging.getLogger("flclash_auto_update")

_INSTALL_CONFIG_RE = re.compile(
    r"(?:flclash|clashmeta|clash)://install-config\?[^\"'\s<>]+",
    re.IGNORECASE,
)
_DIRECT_LINK_RE = re.compile(
    r"https?://[^\s\"'<>]+/link/[A-Za-z0-9_-]+(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)

_LOGIN_PATH_MARKERS = ("/auth/login", "/auth/register", "/login", "/signin")
_CHALLENGE_MARKERS = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "just a moment...",
    "verify you are human",
    "请完成安全验证",
    "hcaptcha",
    "g-recaptcha",
    "recaptcha/api",
)


def _normalize_extracted_url(raw_candidate: str) -> str | None:
    """Decode HTML entities and extract an HTTP(S) subscription URL from a candidate."""
    if not raw_candidate:
        return None
    cleaned = html.unescape(raw_candidate).strip()
    if cleaned.lower().startswith(("clash://", "flclash://", "clashmeta://")):
        return extract_subscription_url_from_uri(cleaned)
    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return None


def _safe_locator_attributes(page: Any, selector: str, attribute: str) -> list[str]:
    """Safely collect attribute values from a Playwright-like page locator."""
    values: list[str] = []
    try:
        locator = page.locator(selector)
        count = locator.count()
        for idx in range(count):
            attr_val = locator.nth(idx).get_attribute(attribute)
            if attr_val:
                values.append(attr_val)
    except Exception:
        return values
    return values


def extract_sub_url_from_html_or_dom(page: Any) -> str | None:
    """Extract a Clash/FlClash subscription URL from the active page DOM or HTML.

    Search order:
    1. ``a[href^="clash://"]``, ``a[href^="flclash://"]``, ``a[href^="clashmeta://"]``
    2. ``[data-clipboard-text]`` (URI scheme or direct ``/link/<token>`` URL)
    3. ``[onclick]`` attributes containing an ``install-config`` URI
    4. Raw page HTML regex scan for ``install-config`` URIs or ``/link/<token>`` URLs
    """
    # 1. Explicit deep-link anchors
    scheme_selectors = (
        'a[href^="clash://" i]',
        'a[href^="flclash://" i]',
        'a[href^="clashmeta://" i]',
    )
    for selector in scheme_selectors:
        for href in _safe_locator_attributes(page, selector, "href"):
            sub_url = _normalize_extracted_url(href)
            if sub_url:
                return sub_url

    # 2. Clipboard copy attributes (URI scheme first, then direct /link/<token>)
    clipboard_values = _safe_locator_attributes(
        page, "[data-clipboard-text]", "data-clipboard-text"
    )
    for val in clipboard_values:
        unescaped = html.unescape(val).strip()
        match = _INSTALL_CONFIG_RE.search(unescaped)
        if match:
            sub_url = _normalize_extracted_url(match.group(0))
            if sub_url:
                return sub_url
    for val in clipboard_values:
        unescaped = html.unescape(val).strip()
        match = _DIRECT_LINK_RE.search(unescaped)
        if match:
            sub_url = _normalize_extracted_url(match.group(0))
            if sub_url:
                return sub_url

    # 3. Inline onclick handlers
    for onclick in _safe_locator_attributes(page, "[onclick]", "onclick"):
        unescaped = html.unescape(onclick)
        match = _INSTALL_CONFIG_RE.search(unescaped)
        if match:
            sub_url = _normalize_extracted_url(match.group(0))
            if sub_url:
                return sub_url

    # 4. Raw HTML fallback
    try:
        raw_html = page.content()
    except Exception:
        return None
    if not raw_html:
        return None

    for match in _INSTALL_CONFIG_RE.finditer(raw_html):
        sub_url = _normalize_extracted_url(match.group(0))
        if sub_url:
            return sub_url

    # Last resort: direct /link/<token> Clash subscription link in HTML
    for match in _DIRECT_LINK_RE.finditer(raw_html):
        candidate = html.unescape(match.group(0))
        if "clash=" in candidate.lower() or "sub=" in candidate.lower():
            sub_url = _normalize_extracted_url(candidate)
            if sub_url:
                return sub_url

    return None


def _is_login_or_challenge_page(page: Any) -> tuple[bool, str]:
    """Return (is_blocked, reason) if the page shows a login wall or bot challenge."""
    try:
        current_url = (page.url or "").lower()
    except Exception:
        current_url = ""

    parsed = urlparse(current_url)
    path = parsed.path.lower()
    for marker in _LOGIN_PATH_MARKERS:
        if marker in path:
            return True, f"redirected to login page ({path})"

    try:
        content = (page.content() or "").lower()
    except Exception:
        content = ""

    for marker in _CHALLENGE_MARKERS:
        if marker in content:
            return True, f"human verification / CAPTCHA detected ({marker})"

    return False, ""


_MULTI_PART_TLDS = frozenset(
    {
        "com.cn",
        "net.cn",
        "org.cn",
        "gov.cn",
        "edu.cn",
        "co.uk",
        "org.uk",
        "ac.uk",
        "com.hk",
        "co.jp",
        "ne.jp",
        "or.jp",
        "com.tw",
        "com.sg",
        "com.au",
    }
)


def _same_base_domain(host_a: str, host_b: str) -> bool:
    """Return True if two hostnames match or share the same registrable base domain."""
    a = (host_a or "").strip().lower().rstrip(".")
    b = (host_b or "").strip().lower().rstrip(".")
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        ipaddress.ip_address(a)
        return False
    except ValueError:
        pass
    try:
        ipaddress.ip_address(b)
        return False
    except ValueError:
        pass

    parts_a = a.split(".")
    parts_b = b.split(".")
    if len(parts_a) < 2 or len(parts_b) < 2:
        return False

    tail_a = ".".join(parts_a[-2:])
    tail_b = ".".join(parts_b[-2:])
    suffix_len = 3 if tail_a in _MULTI_PART_TLDS or tail_b in _MULTI_PART_TLDS else 2
    if len(parts_a) < suffix_len or len(parts_b) < suffix_len:
        return False
    return parts_a[-suffix_len:] == parts_b[-suffix_len:]


def _native_browser_candidates(channel: str) -> list[Path]:
    """Return candidate executable paths for a genuine Windows Edge or Chrome install."""
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app_data = os.environ.get("LOCALAPPDATA", "")

    candidates: list[Path] = []
    if channel == "msedge":
        which_names = ("msedge", "msedge.exe")
        rel_path = Path("Microsoft") / "Edge" / "Application" / "msedge.exe"
        roots = (program_files_x86, program_files, local_app_data)
    elif channel == "chrome":
        which_names = ("chrome", "chrome.exe")
        rel_path = Path("Google") / "Chrome" / "Application" / "chrome.exe"
        roots = (program_files, program_files_x86, local_app_data)
    else:
        return candidates

    seen: set[str] = set()
    for name in which_names:
        found = shutil.which(name)
        if found:
            norm = os.path.normcase(found)
            if norm not in seen:
                seen.add(norm)
                candidates.append(Path(found))

    for root in roots:
        if not root:
            continue
        p = Path(root) / rel_path
        norm = os.path.normcase(str(p))
        if norm not in seen:
            seen.add(norm)
            candidates.append(p)

    return candidates


def _find_native_browser(browser_channel: str = "auto") -> tuple[str, Path] | None:
    """Locate an installed genuine msedge or chrome executable matching ``browser_channel``."""
    normalized = (browser_channel or "auto").strip().lower()
    if normalized == "auto":
        order = ("msedge", "chrome")
    elif normalized == "chrome":
        order = ("chrome",)
    elif normalized == "msedge":
        order = ("msedge",)
    else:
        return None

    for channel in order:
        for candidate in _native_browser_candidates(channel):
            if candidate.is_file():
                logger.debug("Found native browser '%s': %s", channel, candidate)
                return channel, candidate

    return None


def _channel_profile_dir(profile_dir: Path, channel: str | None) -> Path:
    """Return a channel-isolated profile directory so Edge/Chrome cookie stores never collide."""
    if channel:
        return profile_dir / channel
    return profile_dir


def _launch_native_browser_for_login(
    exe: Path,
    tutorial_url: str,
    profile_dir: Path,
    wait_seconds: int = 300,
) -> None:
    """Launch an unmodified native browser directly for manual login and human verification.

    Uses an isolated ``--user-data-dir`` and ``--no-proxy-server`` with zero automation,
    CDP, or evasion flags. Waits for the user to close the browser window so Chromium
    flushes its cookie database cleanly before Playwright reads it.
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(exe),
        f"--user-data-dir={profile_dir}",
        "--no-proxy-server",
        "--no-first-run",
        "--no-default-browser-check",
        tutorial_url,
    ]
    logger.info(
        "Launching unmodified native browser (%s) for manual login: %s",
        exe.name,
        redact_url(tutorial_url),
    )
    print(
        "\n[操作提示] 已启动原版浏览器（无自动化标记），请在弹出窗口中完成：\n"
        "  1. 正常登录账号（务必勾选“记住我”）并完成人机验证；\n"
        "  2. 确认浏览器已打开 FlClash 教程页；\n"
        "  3. 关闭该浏览器窗口，脚本将自动继续提取订阅链接。\n",
        flush=True,
    )
    notify(
        "FlClash Auto-Update 需要登录",
        "请在弹出的原版浏览器中登录并勾选“记住我”，进入教程页后关闭该窗口。",
    )

    proc = subprocess.Popen(cmd)
    try:
        proc.wait(timeout=max(1, wait_seconds))
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Timed out after {wait_seconds}s waiting for the login browser window "
            f"({exe.name}) to close."
        ) from exc

    # Brief settle window so Chromium flushes Cookies / Local State SQLite files to disk.
    time.sleep(1.5)
    logger.info("Native browser window closed; continuing with saved profile.")


def _resolve_browser_channels(browser_channel: str) -> list[str | None]:
    """Return ordered Playwright channel candidates to try when launching Chromium."""
    normalized = (browser_channel or "auto").strip().lower()
    if normalized == "auto":
        return ["msedge", "chrome", None]
    if normalized in ("chromium", "bundled", "default"):
        return [None]
    return [browser_channel.strip()]


def _launch_persistent_context(
    playwright: Any,
    profile_dir: Path,
    headless: bool,
    browser_channel: str,
) -> Any:
    """Launch an isolated persistent Chromium context without using system proxy."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    candidates = _resolve_browser_channels(browser_channel)
    errors: list[str] = []

    for channel in candidates:
        label = channel or "bundled-chromium"
        kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": headless,
            "args": ["--no-proxy-server"],
        }
        if channel is not None:
            kwargs["channel"] = channel
        try:
            logger.debug(
                "Launching browser (channel=%s, headless=%s, profile=%s)",
                label,
                headless,
                profile_dir,
            )
            return playwright.chromium.launch_persistent_context(**kwargs)
        except Exception as exc:
            logger.debug("Browser channel '%s' unavailable: %s", label, exc)
            errors.append(f"{label}: {exc}")

    joined = "; ".join(errors)
    raise RuntimeError(
        "Unable to launch any browser via Playwright. Install Microsoft Edge, "
        "Google Chrome, or run 'playwright install chromium'. Details: " + joined
    )


def _get_or_create_page(context: Any) -> Any:
    if getattr(context, "pages", None):
        return context.pages[0]
    return context.new_page()


def _is_closed_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "target page, context or browser has been closed" in msg
        or "targetclosederror" in msg
        or "browser has been closed" in msg
    )


def _poll_for_subscription_url(
    page: Any,
    tutorial_url: str,
    wait_seconds: int,
    allow_post_login_redirect: bool = True,
) -> str | None:
    """Poll the page passively until a subscription URL is available or timeout expires."""
    deadline = time.monotonic() + max(1, wait_seconds)
    tutorial_parsed = urlparse(tutorial_url)
    tutorial_host = (tutorial_parsed.hostname or tutorial_parsed.netloc).lower()
    tutorial_path = tutorial_parsed.path.lower()

    saw_login_page = False
    redirected_after_login = False

    while time.monotonic() < deadline:
        try:
            sub_url = extract_sub_url_from_html_or_dom(page)
            if sub_url:
                return sub_url

            if allow_post_login_redirect and not redirected_after_login:
                blocked, reason = _is_login_or_challenge_page(page)
                if blocked:
                    if "login" in reason:
                        saw_login_page = True
                elif saw_login_page:
                    cur = urlparse(page.url or "")
                    cur_host = (cur.hostname or cur.netloc).lower()
                    if (
                        _same_base_domain(cur_host, tutorial_host)
                        and (cur.path.lower() != tutorial_path or cur_host != tutorial_host)
                        and not any(m in cur.path.lower() for m in _LOGIN_PATH_MARKERS)
                    ):
                        logger.info(
                            "Login completed; navigating to tutorial page to read link."
                        )
                        redirected_after_login = True
                        try:
                            page.goto(
                                tutorial_url,
                                wait_until="domcontentloaded",
                                timeout=30_000,
                            )
                        except Exception as nav_exc:
                            logger.debug("Post-login navigation warning: %s", nav_exc)
        except Exception as exc:
            if _is_closed_error(exc):
                logger.warning("Browser window was closed before a link was extracted.")
                return None
            logger.debug("Transient error while inspecting page: %s", exc)

        time.sleep(2.0)

    return None


def _import_sync_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run 'pip install playwright' "
            "(and optionally 'playwright install chromium')."
        ) from exc
    return sync_playwright


def _read_url_with_playwright(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str,
    headless: bool,
    wait_seconds: float,
    allow_post_login_redirect: bool = False,
    stop_on_block: bool = True,
) -> tuple[str | None, str]:
    """Open ``tutorial_url`` with Playwright and attempt to extract the subscription URL.

    Always closes the Playwright context before returning ``(sub_url, reason)``.
    """
    sync_playwright = _import_sync_playwright()
    reason = "subscription link not found"

    with sync_playwright() as p:
        context = _launch_persistent_context(
            p,
            profile_dir=profile_dir,
            headless=headless,
            browser_channel=browser_channel,
        )
        try:
            page = _get_or_create_page(context)
            mode_label = "headless" if headless else "visible"
            logger.info(
                "Trying %s browser extraction (channel=%s): %s",
                mode_label,
                browser_channel,
                redact_url(tutorial_url),
            )
            try:
                page.goto(tutorial_url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:
                reason = f"navigation error: {exc}"
                logger.warning("%s navigation failed: %s", mode_label.capitalize(), exc)
                return None, reason

            if allow_post_login_redirect:
                sub_url = _poll_for_subscription_url(
                    page,
                    tutorial_url=tutorial_url,
                    wait_seconds=max(1, int(wait_seconds)),
                    allow_post_login_redirect=True,
                )
                if sub_url:
                    return sub_url, ""
                return None, "timed out or window closed"

            deadline = time.monotonic() + max(1.0, wait_seconds)
            while time.monotonic() < deadline:
                try:
                    sub_url = extract_sub_url_from_html_or_dom(page)
                    if sub_url:
                        return sub_url, ""
                    if stop_on_block:
                        blocked, block_reason = _is_login_or_challenge_page(page)
                        if blocked:
                            return None, block_reason
                except Exception as exc:
                    if _is_closed_error(exc):
                        return None, "browser window closed"
                    logger.debug("Transient error while inspecting page: %s", exc)
                time.sleep(1.0)
            return None, reason
        finally:
            try:
                context.close()
            except Exception:
                pass


def _extract_after_native_login(
    tutorial_url: str,
    profile_dir: Path,
    channel: str,
) -> tuple[str | None, str]:
    """Read the saved session after a native browser login (headless, then brief visible read)."""
    sub_url, reason = _read_url_with_playwright(
        tutorial_url=tutorial_url,
        profile_dir=profile_dir,
        browser_channel=channel,
        headless=True,
        wait_seconds=8.0,
        allow_post_login_redirect=False,
        stop_on_block=True,
    )
    if sub_url:
        return sub_url, ""

    logger.info(
        "Headless post-login read did not extract link (%s); trying brief visible read (10s).",
        reason,
    )
    return _read_url_with_playwright(
        tutorial_url=tutorial_url,
        profile_dir=profile_dir,
        browser_channel=channel,
        headless=False,
        wait_seconds=10.0,
        allow_post_login_redirect=False,
        stop_on_block=True,
    )


def setup_login_session(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str = "auto",
    wait_seconds: int = 300,
) -> str | None:
    """Open an isolated browser so the user can log in once manually.

    Prefers launching the genuine unmodified Edge/Chrome executable directly (no
    Playwright automation flags) so Cloudflare Turnstile / human verification works
    normally, then reads the saved session with the matching Playwright channel once
    the user closes the window. Falls back to Playwright visible polling only if no
    native Edge/Chrome executable is found.
    """
    if not tutorial_url:
        raise ValueError("tutorial_url must be configured in config.json first.")

    native = _find_native_browser(browser_channel)
    if native is not None:
        channel, exe = native
        effective_profile_dir = _channel_profile_dir(profile_dir, channel)
        _launch_native_browser_for_login(
            exe=exe,
            tutorial_url=tutorial_url,
            profile_dir=effective_profile_dir,
            wait_seconds=wait_seconds,
        )
        sub_url, reason = _extract_after_native_login(
            tutorial_url=tutorial_url,
            profile_dir=effective_profile_dir,
            channel=channel,
        )
        if sub_url:
            logger.info(
                "Successfully extracted subscription URL: %s", redact_url(sub_url)
            )
        else:
            logger.warning(
                "No subscription URL extracted after closing native browser (%s).",
                reason,
            )
        return sub_url

    logger.info(
        "No native Edge/Chrome found for channel '%s'; falling back to Playwright visible login.",
        browser_channel,
    )
    notify(
        "FlClash Auto-Update",
        "请在弹出的浏览器窗口中登录并勾选“记住我”，完成后将自动提取订阅链接。",
    )
    sub_url, _reason = _read_url_with_playwright(
        tutorial_url=tutorial_url,
        profile_dir=profile_dir,
        browser_channel=browser_channel,
        headless=False,
        wait_seconds=wait_seconds,
        allow_post_login_redirect=True,
    )
    if sub_url:
        logger.info(
            "Successfully extracted subscription URL: %s", redact_url(sub_url)
        )
    else:
        logger.warning("No subscription URL extracted before timeout/close.")
    return sub_url


def extract_subscription_url_via_browser(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str = "auto",
    login_wait_seconds: int = 180,
) -> str:
    """Extract the subscription URL using headless mode first, falling back to manual login.

    When a native Edge/Chrome browser is available, both Step 1 (headless read) and
    Step 2 (unmodified native login window) share the same channel and channel-scoped
    profile directory so Windows cookie encryption contexts always match.

    Raises ``RuntimeError`` if no subscription URL can be obtained within the timeout.
    """
    if not tutorial_url:
        raise ValueError("tutorial_url must be configured in config.json first.")

    native = _find_native_browser(browser_channel)
    if native is not None:
        channel, exe = native
        effective_profile_dir = _channel_profile_dir(profile_dir, channel)
        pw_channel = channel
    else:
        channel, exe = None, None
        effective_profile_dir = profile_dir
        pw_channel = browser_channel

    # Step 1: Try headless extraction using the persisted login session
    sub_url, headless_reason = _read_url_with_playwright(
        tutorial_url=tutorial_url,
        profile_dir=effective_profile_dir,
        browser_channel=pw_channel,
        headless=True,
        wait_seconds=8.0,
        allow_post_login_redirect=False,
        stop_on_block=True,
    )
    if sub_url:
        logger.info("Headless extraction succeeded: %s", redact_url(sub_url))
        return sub_url

    # Step 2: Headless session expired or challenge detected -> Playwright is already closed.
    logger.warning(
        "Headless extraction unavailable (%s). Prompting user for manual login.",
        headless_reason,
    )

    if exe is not None and channel is not None:
        _launch_native_browser_for_login(
            exe=exe,
            tutorial_url=tutorial_url,
            profile_dir=effective_profile_dir,
            wait_seconds=login_wait_seconds,
        )
        sub_url, post_reason = _extract_after_native_login(
            tutorial_url=tutorial_url,
            profile_dir=effective_profile_dir,
            channel=channel,
        )
        if sub_url:
            logger.info(
                "Browser fallback extraction succeeded: %s", redact_url(sub_url)
            )
            return sub_url
        raise RuntimeError(
            f"Unable to extract a subscription URL after native browser login ({post_reason})."
        )

    notify(
        "FlClash Auto-Update 需要登录",
        "登录状态已失效或需要人工验证，请在弹出的浏览器窗口中登录。",
    )
    sub_url, _reason = _read_url_with_playwright(
        tutorial_url=tutorial_url,
        profile_dir=effective_profile_dir,
        browser_channel=pw_channel,
        headless=False,
        wait_seconds=login_wait_seconds,
        allow_post_login_redirect=True,
    )
    if sub_url:
        logger.info(
            "Browser fallback extraction succeeded: %s", redact_url(sub_url)
        )
        return sub_url

    raise RuntimeError(
        f"Timed out after {login_wait_seconds}s waiting for a subscription URL from "
        "the browser session."
    )
