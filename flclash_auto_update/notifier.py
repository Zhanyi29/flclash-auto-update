"""Logging setup and best-effort Windows toast notifications."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "flclash_auto_update"

_TOAST_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$title = $env:FLCLASH_NOTIFY_TITLE
$msg = $env:FLCLASH_NOTIFY_MSG
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$escapedTitle = [System.Security.SecurityElement]::Escape($title)
$escapedMsg = [System.Security.SecurityElement]::Escape($msg)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastText02'><text id='1'>$escapedTitle</text><text id='2'>$escapedMsg</text></binding></visual></toast>")
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('FlClash Auto Update')
$notifier.Show($toast)
"""


def setup_logging(state_dir: Path, verbose: bool = False) -> logging.Logger:
    """Configure rotating file logging under state_dir/logs/updater.log and stderr logging."""
    log_dir = Path(state_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "updater.log"

    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False

    # Clear existing handlers to avoid duplicate lines if re-initialized.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger


def notify(title: str, message: str) -> None:
    """Send a best-effort Windows toast notification with silent fallback to logging."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.info("Notify: %s - %s", title, message)

    if sys.platform != "win32":
        return

    try:
        env = os.environ.copy()
        env["FLCLASH_NOTIFY_TITLE"] = str(title)
        env["FLCLASH_NOTIFY_MSG"] = str(message)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                _TOAST_PS_SCRIPT,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            creationflags=creationflags,
        )
    except Exception as exc:
        logger.debug("Toast notification unavailable: %s", exc)
