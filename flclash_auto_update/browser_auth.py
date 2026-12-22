"""Browser-based subscription URL extraction using an isolated Playwright profile.

Never attempts to solve, click through, or bypass CAPTCHAs, Cloudflare Turnstile,
or any anti-bot challenge. When a login wall or challenge is detected, execution
pauses and prompts the user to complete it manually in a visible browser window.
"""

from __future__ import annotations

import html
import logging
import re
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
    tutorial_host = tutorial_parsed.netloc.lower()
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
                    if (
                        cur.netloc.lower() == tutorial_host
                        and cur.path.lower() != tutorial_path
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


def setup_login_session(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str = "auto",
    wait_seconds: int = 300,
) -> str | None:
    """Open a visible isolated browser so the user can log in once manually.

    Returns the extracted subscription URL when found, or ``None`` if timed out
    or closed by the user.
    """
    if not tutorial_url:
        raise ValueError("tutorial_url must be configured in config.json first.")

    sync_playwright = _import_sync_playwright()

    with sync_playwright() as p:
        context = _launch_persistent_context(
            p, profile_dir=profile_dir, headless=False, browser_channel=browser_channel
        )
        try:
            page = _get_or_create_page(context)
            logger.info("Opening tutorial page for first-time login: %s", redact_url(tutorial_url))
            page.goto(tutorial_url, wait_until="domcontentloaded", timeout=30_000)
            notify(
                "FlClash Auto-Update",
                "请在弹出的浏览器窗口中登录并勾选“记住我”，完成后将自动提取订阅链接。",
            )
            sub_url = _poll_for_subscription_url(
                page,
                tutorial_url=tutorial_url,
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
        finally:
            try:
                context.close()
            except Exception:
                pass


def extract_subscription_url_via_browser(
    tutorial_url: str,
    profile_dir: Path,
    browser_channel: str = "auto",
    login_wait_seconds: int = 180,
) -> str:
    """Extract the subscription URL using headless mode first, falling back to visible login.

    Raises ``RuntimeError`` if no subscription URL can be obtained within the timeout.
    """
    if not tutorial_url:
        raise ValueError("tutorial_url must be configured in config.json first.")

    sync_playwright = _import_sync_playwright()

    # Step 1: Try headless extraction using the persisted login session
    headless_reason = "subscription link not found"
    with sync_playwright() as p:
        context = _launch_persistent_context(
            p, profile_dir=profile_dir, headless=True, browser_channel=browser_channel
        )
        try:
            page = _get_or_create_page(context)
            logger.info("Trying headless browser extraction: %s", redact_url(tutorial_url))
            try:
                page.goto(tutorial_url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:
                headless_reason = f"navigation error: {exc}"
                logger.warning("Headless navigation failed: %s", exc)
            else:
                # Allow short window for client-side scripts to render import buttons
                headless_deadline = time.monotonic() + 8.0
                while time.monotonic() < headless_deadline:
                    sub_url = extract_sub_url_from_html_or_dom(page)
                    if sub_url:
                        logger.info(
                            "Headless extraction succeeded: %s", redact_url(sub_url)
                        )
                        return sub_url
                    blocked, reason = _is_login_or_challenge_page(page)
                    if blocked:
                        headless_reason = reason
                        break
                    time.sleep(1.0)
        finally:
            try:
                context.close()
            except Exception:
                pass

    # Step 2: Headless session expired or challenge detected -> prompt human login
    logger.warning(
        "Headless extraction unavailable (%s). Opening visible browser for manual login.",
        headless_reason,
    )
    notify(
        "FlClash Auto-Update 需要登录",
        "登录状态已失效或需要人工验证，请在弹出的浏览器窗口中登录。",
    )

    with sync_playwright() as p:
        context = _launch_persistent_context(
            p, profile_dir=profile_dir, headless=False, browser_channel=browser_channel
        )
        try:
            page = _get_or_create_page(context)
            try:
                page.goto(tutorial_url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as exc:
                logger.warning("Visible browser navigation warning: %s", exc)
            sub_url = _poll_for_subscription_url(
                page,
                tutorial_url=tutorial_url,
                wait_seconds=login_wait_seconds,
                allow_post_login_redirect=True,
            )
            if sub_url:
                logger.info(
                    "Browser fallback extraction succeeded: %s", redact_url(sub_url)
                )
                return sub_url
        finally:
            try:
                context.close()
            except Exception:
                pass

    raise RuntimeError(
        f"Timed out after {login_wait_seconds}s waiting for a subscription URL from "
        "the browser session."
    )
