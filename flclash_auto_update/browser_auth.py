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

_COPY_BUTTON_SELECTOR = 'button, a, [role="button"], .btn, [onclick]'
_COPY_BUTTON_PATTERNS = (
    re.compile(r"复制\s*clash\s*订阅(?:链接|地址)", re.IGNORECASE),
    re.compile(r"复制\s*订阅(?:链接|地址)", re.IGNORECASE),
    re.compile(r"复制\s*clash", re.IGNORECASE),
    re.compile(r"copy\s*clash(?:\s*(?:subscription|link|url))?", re.IGNORECASE),
    re.compile(r"copy\s*subscription(?:\s*(?:link|url))?", re.IGNORECASE),
)
_EXCLUDED_COPY_LABEL_RE = re.compile(r"一键导入|import", re.IGNORECASE)

_CLIPBOARD_CAPTURE_INIT_SCRIPT = """
(() => {
  if (window.__flclash_clipboard_hook_installed) return;
  window.__flclash_clipboard_hook_installed = true;
  window.__flclash_captured_text = "";
  const record = (text) => {
    if (typeof text === "string" && text.trim()) {
      window.__flclash_captured_text = text.trim();
    }
  };
  const wrapWriteText = (target) => {
    if (!target || typeof target.writeText !== "function") return;
    const orig = target.writeText;
    if (orig.__flclash_wrapped) return;
    const wrapped = function(text) {
      try { record(String(text ?? "")); } catch (_e) {}
      return orig.call(this, text);
    };
    wrapped.__flclash_wrapped = true;
    try {
      Object.defineProperty(target, "writeText", {
        configurable: true,
        writable: true,
        value: wrapped,
      });
    } catch (_e) {
      try { target.writeText = wrapped; } catch (_e2) {}
    }
  };
  if (typeof Clipboard !== "undefined" && Clipboard.prototype) {
    wrapWriteText(Clipboard.prototype);
  }
  try {
    if (navigator.clipboard) {
      wrapWriteText(navigator.clipboard);
    }
  } catch (_e) {}
  const origExecCommand = document.execCommand;
  if (typeof origExecCommand === "function") {
    document.execCommand = function(commandId, showUI, value) {
      if (String(commandId || "").toLowerCase() === "copy") {
        try {
          let captured = "";
          const sel = window.getSelection ? window.getSelection() : null;
          if (sel) {
            captured = String(sel.toString() || "");
          }
          const active = document.activeElement;
          if (!captured && active && typeof active.value === "string") {
            captured = active.value;
          }
          if (!captured && active && typeof active.textContent === "string") {
            captured = active.textContent;
          }
          record(captured);
        } catch (_e) {}
      }
      return origExecCommand.apply(this, arguments);
    };
  }
  document.addEventListener("copy", (event) => {
    try {
      const cd = event.clipboardData;
      if (!cd) return;
      const existing = typeof cd.getData === "function" ? cd.getData("text/plain") : "";
      if (existing) record(existing);
      if (typeof cd.setData === "function" && !cd.setData.__flclash_wrapped) {
        const origSetData = cd.setData;
        const wrappedSetData = function(type, data) {
          try {
            if (!type || String(type).toLowerCase().includes("text")) {
              record(String(data ?? ""));
            }
          } catch (_e) {}
          return origSetData.apply(this, arguments);
        };
        wrappedSetData.__flclash_wrapped = true;
        try { cd.setData = wrappedSetData; } catch (_e) {}
      }
    } catch (_e) {}
  }, true);
})();
"""


def _extract_url_from_text(raw_text: str) -> str | None:
    """Normalize a direct URL, deep-link URI, or text snippet containing one."""
    if not raw_text:
        return None
    direct = _normalize_extracted_url(raw_text)
    if direct:
        return direct
    unescaped = html.unescape(raw_text).strip()
    for regex in (_INSTALL_CONFIG_RE, _DIRECT_LINK_RE):
        match = regex.search(unescaped)
        if match:
            normalized = _normalize_extracted_url(match.group(0))
            if normalized:
                return normalized
    return None


def _install_clipboard_capture_hook(page: Any) -> None:
    """Install passive clipboard/execCommand capture hooks before page navigation."""
    add_init_script = getattr(page, "add_init_script", None)
    if not callable(add_init_script):
        return
    try:
        add_init_script(_CLIPBOARD_CAPTURE_INIT_SCRIPT)
    except Exception as exc:
        logger.debug("Unable to install clipboard capture init script: %s", exc)


def _read_captured_clipboard_url(page: Any) -> str | None:
    """Return a normalized subscription URL from ``window.__flclash_captured_text`` if any."""
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return None
    try:
        captured = evaluate("() => window.__flclash_captured_text || ''")
    except Exception:
        return None
    if not isinstance(captured, str) or not captured.strip():
        return None
    return _extract_url_from_text(captured)


def _find_copy_button_locator(page: Any) -> Any | None:
    """Locate the highest-priority visible Clash copy-subscription button or link."""
    try:
        locator = page.locator(_COPY_BUTTON_SELECTOR)
        count = locator.count()
    except Exception:
        return None

    candidates: list[tuple[int, int, Any]] = []
    for idx in range(count):
        item = locator.nth(idx)
        try:
            is_visible = getattr(item, "is_visible", None)
            if callable(is_visible) and not is_visible():
                continue
            text = ""
            inner_text = getattr(item, "inner_text", None)
            if callable(inner_text):
                text = inner_text() or ""
            else:
                text_content = getattr(item, "text_content", None)
                if callable(text_content):
                    text = text_content() or ""
        except Exception:
            continue

        normalized_text = " ".join(text.split())
        if not normalized_text or len(normalized_text) > 80:
            continue
        if _EXCLUDED_COPY_LABEL_RE.search(normalized_text):
            continue

        for priority, pattern in enumerate(_COPY_BUTTON_PATTERNS):
            if pattern.search(normalized_text):
                candidates.append((priority, idx, item))
                break

    if not candidates:
        return None
    candidates.sort(key=lambda entry: (entry[0], entry[1]))
    return candidates[0][2]


def _extract_sub_url_by_clicking_copy_button(
    page: Any,
    timeout_seconds: float = 5.0,
    button: Any | None = None,
) -> str | None:
    """Click a visible Clash copy-subscription button and wait for a captured or DOM URL."""
    already_captured = _read_captured_clipboard_url(page)
    if already_captured:
        return already_captured

    target = button if button is not None else _find_copy_button_locator(page)
    if target is None:
        return None

    try:
        logger.debug("Clicking Clash copy-subscription button to capture link.")
        target.click(timeout=3_000)
    except Exception as exc:
        logger.debug("Failed to click copy-subscription button: %s", exc)
        return None

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        captured_url = _read_captured_clipboard_url(page)
        if captured_url:
            return captured_url
        dom_url = extract_sub_url_from_html_or_dom(page)
        if dom_url:
            return dom_url
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)

    return None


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
    parsed_url = urlparse(tutorial_url or "")
    if parsed_url.scheme.lower() not in ("http", "https") or not parsed_url.netloc:
        raise ValueError(
            f"Refusing to launch native browser with non-HTTP(S) tutorial_url: "
            f"{redact_url(tutorial_url)}"
        )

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
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass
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
    clicked_copy_urls: set[str] = set()

    while time.monotonic() < deadline:
        try:
            sub_url = extract_sub_url_from_html_or_dom(page)
            if sub_url:
                return sub_url

            captured_url = _read_captured_clipboard_url(page)
            if captured_url:
                return captured_url

            blocked, reason = _is_login_or_challenge_page(page)
            if blocked:
                if allow_post_login_redirect and "login" in reason:
                    saw_login_page = True
            else:
                cur_url = str(getattr(page, "url", "") or "")
                if cur_url not in clicked_copy_urls:
                    copy_btn = _find_copy_button_locator(page)
                    if copy_btn is not None:
                        clicked_copy_urls.add(cur_url)
                        remaining = max(0.5, min(5.0, deadline - time.monotonic()))
                        sub_url = _extract_sub_url_by_clicking_copy_button(
                            page, timeout_seconds=remaining, button=copy_btn
                        )
                        if sub_url:
                            return sub_url

                if allow_post_login_redirect and not redirected_after_login and saw_login_page:
                    cur = urlparse(cur_url)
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
            _install_clipboard_capture_hook(page)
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
            clicked_copy = False
            while time.monotonic() < deadline:
                try:
                    sub_url = extract_sub_url_from_html_or_dom(page)
                    if sub_url:
                        return sub_url, ""
                    captured_url = _read_captured_clipboard_url(page)
                    if captured_url:
                        return captured_url, ""
                    if stop_on_block:
                        blocked, block_reason = _is_login_or_challenge_page(page)
                        if blocked:
                            return None, block_reason
                    if not clicked_copy:
                        copy_btn = _find_copy_button_locator(page)
                        if copy_btn is not None:
                            clicked_copy = True
                            remaining = max(0.5, min(5.0, deadline - time.monotonic()))
                            sub_url = _extract_sub_url_by_clicking_copy_button(
                                page, timeout_seconds=remaining, button=copy_btn
                            )
                            if sub_url:
                                return sub_url, ""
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
