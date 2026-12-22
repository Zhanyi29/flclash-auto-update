"""FlClash process lifecycle, proxy health checks, Windows proxy cleanup, and atomic updates."""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("flclash_auto_update")

_INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
_INTERNET_OPTION_SETTINGS_CHANGED = 39
_INTERNET_OPTION_REFRESH = 37
_FLCLASH_IMAGES = ("FlClash.exe", "FlClashCore.exe")


class SingleInstanceLock:
    """Cross-platform single-instance advisory file lock."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._fh: Any = None

    def __enter__(self) -> SingleInstanceLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.lock_path, "a+b")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise RuntimeError(
                f"Another updater instance is already running (lock: {self.lock_path})"
            ) from exc

        fh.seek(0)
        fh.truncate(0)
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
        self._fh = fh
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fh.close()
            finally:
                self._fh = None


def _is_process_running(image_name: str) -> bool:
    if sys.platform != "win32":
        return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=creationflags,
        )
        return image_name.lower() in (proc.stdout or "").lower()
    except Exception as exc:
        logger.debug("tasklist check failed for %s: %s", image_name, exc)
        return False


def is_flclash_running() -> bool:
    """Return True if FlClash.exe is currently running."""
    return _is_process_running("FlClash.exe")


def check_proxy_health(
    mixed_port: int,
    url: str = "https://www.gstatic.com/generate_204",
    timeout: float = 8.0,
    retries: int = 2,
) -> bool:
    """Check whether the local HTTP mixed proxy can reach url with HTTP 200 or 204."""
    attempts = max(1, int(retries))
    proxy_url = f"http://127.0.0.1:{int(mixed_port)}"

    for attempt in range(1, attempts + 1):
        try:
            with httpx.Client(
                proxy=proxy_url,
                trust_env=False,
                timeout=timeout,
                follow_redirects=False,
            ) as client:
                resp = client.get(url)
            if resp.status_code in (200, 204):
                return True
            logger.debug(
                "Proxy health check attempt %d/%d returned HTTP %s",
                attempt,
                attempts,
                resp.status_code,
            )
        except Exception as exc:
            logger.debug(
                "Proxy health check attempt %d/%d failed: %s",
                attempt,
                attempts,
                exc,
            )
        if attempt < attempts:
            time.sleep(1.5)
    return False


def get_system_proxy_enabled() -> bool:
    """Return True if the Windows per-user WinINet system proxy is enabled."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS_KEY, 0, winreg.KEY_READ
        ) as key:
            value, _ = winreg.QueryValueEx(key, "ProxyEnable")
            return bool(int(value))
    except OSError:
        return False


def disable_system_proxy() -> None:
    """Disable the Windows per-user WinINet system proxy and notify active apps."""
    if sys.platform != "win32":
        return
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)

        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, _INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
        wininet.InternetSetOptionW(0, _INTERNET_OPTION_REFRESH, 0, 0)
        logger.info("Windows system proxy disabled.")
    except Exception as exc:
        logger.warning("Failed to disable Windows system proxy: %s", exc)


def stop_flclash(timeout: float = 8.0) -> None:
    """Terminate FlClash.exe and FlClashCore.exe, wait for exit, and clear system proxy."""
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for image in _FLCLASH_IMAGES:
            subprocess.run(
                ["taskkill", "/F", "/IM", image],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                creationflags=creationflags,
            )

        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            if not any(_is_process_running(img) for img in _FLCLASH_IMAGES):
                break
            time.sleep(0.25)

    disable_system_proxy()


def backup_profile(
    profile_path: Path, backup_dir: Path, keep: int = 5
) -> Path | None:
    """Copy an existing profile YAML to backup_dir with timestamp and prune old backups."""
    src = Path(profile_path)
    if not src.is_file():
        return None

    dst_dir = Path(backup_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = dst_dir / f"{src.stem}_{timestamp}{src.suffix}"
    shutil.copy2(src, backup_path)

    prefix = f"{src.stem}_"
    backups = sorted(
        (
            p
            for p in dst_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix) and p.suffix == src.suffix
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    max_keep = max(0, int(keep))
    for old_backup in backups[max_keep:]:
        try:
            old_backup.unlink()
        except OSError as exc:
            logger.debug("Failed to prune old backup %s: %s", old_backup, exc)

    logger.info("Backed up profile to %s", backup_path)
    return backup_path


def atomic_write_profile(profile_path: Path, content: bytes) -> None:
    """Atomically write profile YAML bytes using a temp file, fsync, and os.replace."""
    target = Path(profile_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}_", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_port_listening(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def start_flclash(
    flclash_exe: Path, mixed_port: int, wait_timeout: float = 15.0
) -> bool:
    """Launch FlClash.exe detached and wait until mixed_port accepts TCP connections."""
    exe = Path(flclash_exe)
    if not exe.is_file():
        logger.error("FlClash executable not found: %s", exe)
        return False

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )

    try:
        subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    except OSError as exc:
        logger.error("Failed to launch FlClash (%s): %s", exe, exc)
        return False

    deadline = time.monotonic() + max(1.0, float(wait_timeout))
    while time.monotonic() < deadline:
        if is_flclash_running() and _is_port_listening(mixed_port):
            logger.info("FlClash started and listening on 127.0.0.1:%d", mixed_port)
            return True
        time.sleep(0.4)

    logger.warning(
        "Timed out waiting for FlClash to listen on 127.0.0.1:%d", mixed_port
    )
    return False


def rollback_profile(
    profile_path: Path, backup_path: Path, flclash_exe: Path, mixed_port: int
) -> bool:
    """Stop FlClash, restore backup_path atomically, and restart FlClash."""
    logger.warning("Rolling back profile %s from %s", profile_path, backup_path)
    stop_flclash()

    backup = Path(backup_path)
    if not backup.is_file():
        logger.error("Rollback backup file not found: %s", backup)
        disable_system_proxy()
        return False

    try:
        atomic_write_profile(profile_path, backup.read_bytes())
    except OSError as exc:
        logger.error("Failed to restore backup %s: %s", backup, exc)
        disable_system_proxy()
        return False

    started = start_flclash(flclash_exe, mixed_port)
    if not started:
        disable_system_proxy()
    return started
