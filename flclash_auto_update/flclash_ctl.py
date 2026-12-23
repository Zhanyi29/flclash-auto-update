"""FlClash process lifecycle, proxy health checks, Windows proxy cleanup, and atomic updates."""

from __future__ import annotations

import base64
import csv
import ctypes
import io
import json
import logging
import os
import shutil
import socket
import sqlite3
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
            errors="replace",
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


_TH32CS_SNAPPROCESS = 0x00000002


def _get_pids_via_toolhelp(image_name: str) -> set[int]:
    """Enumerate matching process PIDs via Windows Toolhelp32 API (zero console flash)."""
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == invalid_handle:
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot failed")

    target = image_name.lower()
    pids: set[int] = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == target:
                    pids.add(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return pids


def _get_pids_via_tasklist(image_name: str) -> set[int]:
    """Fallback PID lookup using tasklist CSV output."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=5,
        check=False,
        creationflags=creationflags,
    )
    target = image_name.lower()
    pids: set[int] = set()
    for row in csv.reader(io.StringIO(proc.stdout or "")):
        if len(row) >= 2 and row[0].strip().lower() == target:
            try:
                pids.add(int(row[1].strip()))
            except ValueError:
                continue
    return pids


def get_flclash_pids(image_name: str = "FlClash.exe") -> set[int]:
    """Return PIDs of running image_name processes using Toolhelp32 (tasklist fallback)."""
    if sys.platform != "win32":
        return set()
    try:
        return _get_pids_via_toolhelp(image_name)
    except Exception as exc:
        logger.debug("Toolhelp32 PID lookup failed for %s: %s; falling back to tasklist", image_name, exc)
    try:
        return _get_pids_via_tasklist(image_name)
    except Exception as exc:
        logger.debug("tasklist PID lookup failed for %s: %s", image_name, exc)
        return set()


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


def backup_database(
    data_dir: Path, backup_dir: Path, keep: int = 5
) -> Path | None:
    """Copy FlClash database.sqlite to backup_dir with timestamp and prune old backups."""
    src = Path(data_dir) / "database.sqlite"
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
            logger.debug("Failed to prune old database backup %s: %s", old_backup, exc)

    logger.info("Backed up database to %s", backup_path)
    return backup_path


def set_profile_selected_node(
    data_dir: Path, profile_id: str, group_name: str, node_name: str
) -> bool:
    """Safely update profiles.selected_map in database.sqlite while FlClash is stopped."""
    pid_str = str(profile_id or "").strip()
    if not pid_str or not group_name or not node_name:
        logger.warning(
            "Skipping selected_map update: missing profile_id, group_name, or node_name."
        )
        return False

    if is_flclash_running():
        logger.warning(
            "Refusing to modify database.sqlite selected_map while FlClash is running."
        )
        return False

    db_path = Path(data_dir) / "database.sqlite"
    if not db_path.is_file():
        logger.warning("Skipping selected_map update: database not found at %s", db_path)
        return False

    conn: sqlite3.Connection | None = None
    in_tx = False
    try:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True

        columns = {row[1] for row in conn.execute("PRAGMA table_info(profiles)").fetchall()}
        if "id" not in columns or "selected_map" not in columns:
            conn.execute("ROLLBACK")
            in_tx = False
            logger.warning(
                "Skipping selected_map update: profiles table missing required columns."
            )
            return False

        try:
            pid_val: int | str = int(pid_str)
        except ValueError:
            pid_val = pid_str

        row = conn.execute(
            "SELECT id, selected_map FROM profiles WHERE id = ? LIMIT 1",
            (pid_val,),
        ).fetchone()
        if row is None and isinstance(pid_val, int):
            row = conn.execute(
                "SELECT id, selected_map FROM profiles WHERE CAST(id AS TEXT) = ? LIMIT 1",
                (pid_str,),
            ).fetchone()

        if row is None:
            conn.execute("ROLLBACK")
            in_tx = False
            logger.warning(
                "Skipping selected_map update: profile id '%s' not found in database.",
                pid_str,
            )
            return False

        row_id, raw_selected_map = row
        selected_map: dict[str, Any] = {}
        if raw_selected_map is not None:
            if isinstance(raw_selected_map, str):
                stripped = raw_selected_map.strip()
                if stripped:
                    parsed = json.loads(stripped)
                    if not isinstance(parsed, dict):
                        conn.execute("ROLLBACK")
                        in_tx = False
                        logger.warning(
                            "Skipping selected_map update: existing JSON is not an object."
                        )
                        return False
                    selected_map = parsed
            else:
                conn.execute("ROLLBACK")
                in_tx = False
                logger.warning(
                    "Skipping selected_map update: unexpected selected_map type %s.",
                    type(raw_selected_map).__name__,
                )
                return False

        selected_map[group_name] = node_name
        updated_json = json.dumps(
            selected_map, ensure_ascii=False, separators=(",", ":")
        )
        conn.execute(
            "UPDATE profiles SET selected_map = ? WHERE id = ?",
            (updated_json, row_id),
        )
        conn.execute("COMMIT")
        in_tx = False
        return True
    except (sqlite3.Error, json.JSONDecodeError, OSError) as exc:
        if conn is not None and in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        logger.warning("Failed to update selected_map in %s: %s", db_path, exc)
        return False
    finally:
        if conn is not None:
            conn.close()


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


def launch_flclash_only(flclash_exe: Path) -> int | None:
    """Launch FlClash.exe detached without waiting for mixed_port; return PID or None."""
    exe = Path(flclash_exe)
    if not exe.is_file():
        logger.error("FlClash executable not found: %s", exe)
        return None

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )

    try:
        proc = subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        logger.info("Launched FlClash executable (pid=%s): %s", proc.pid, exe)
        return proc.pid
    except OSError as exc:
        logger.error("Failed to launch FlClash (%s): %s", exe, exc)
        return None


def start_flclash(
    flclash_exe: Path, mixed_port: int, wait_timeout: float = 15.0
) -> bool:
    """Launch FlClash.exe detached and wait until mixed_port accepts TCP connections."""
    if launch_flclash_only(flclash_exe) is None:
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


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _resolve_pythonw_exe() -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return exe


def _resolve_desktop_dir() -> Path:
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    "[Environment]::GetFolderPath('Desktop')",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
                check=False,
                creationflags=creationflags,
            )
            desktop_str = (proc.stdout or "").strip()
            if proc.returncode == 0 and desktop_str:
                return Path(desktop_str)
        except Exception as exc:
            logger.debug("PowerShell Desktop path lookup failed: %s", exc)
    return Path.home() / "Desktop"


def create_desktop_launcher_shortcut(
    repo_root: Path,
    flclash_exe: Path,
    *,
    entry_script: Path | None = None,
    shortcut_name: str = "FlClash (自动更新).lnk",
    pythonw_exe: Path | None = None,
    desktop_dir: Path | None = None,
) -> Path:
    """Create a Desktop shortcut that runs --launch via pythonw.exe with FlClash's real icon."""
    if sys.platform != "win32":
        raise RuntimeError("Desktop shortcut creation is only supported on Windows.")

    target_desktop = Path(desktop_dir) if desktop_dir is not None else _resolve_desktop_dir()
    target_desktop.mkdir(parents=True, exist_ok=True)
    shortcut_path = target_desktop / shortcut_name

    target_pythonw = Path(pythonw_exe) if pythonw_exe is not None else _resolve_pythonw_exe()
    work_dir = Path(repo_root)
    exe_path = Path(flclash_exe)

    if entry_script is not None:
        arguments = f'"{Path(entry_script)}"'
    else:
        arguments = "-m flclash_auto_update --launch"

    icon_location = f"{exe_path},0"
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$shell = New-Object -ComObject WScript.Shell\n"
        f"$shortcut = $shell.CreateShortcut({_ps_quote(str(shortcut_path))})\n"
        f"$shortcut.TargetPath = {_ps_quote(str(target_pythonw))}\n"
        f"$shortcut.Arguments = {_ps_quote(arguments)}\n"
        f"$shortcut.WorkingDirectory = {_ps_quote(str(work_dir))}\n"
        f"$shortcut.IconLocation = {_ps_quote(icon_location)}\n"
        "$shortcut.Description = 'FlClash (启动前自动检查并更新订阅)'\n"
        "$shortcut.Save()\n"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
        check=False,
        creationflags=creationflags,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"Failed to create desktop shortcut: {detail}")

    logger.info("Created desktop launcher shortcut: %s", shortcut_path)
    return shortcut_path


def rollback_profile(
    profile_path: Path,
    backup_path: Path,
    flclash_exe: Path,
    mixed_port: int,
    *,
    db_backup_path: Path | None = None,
    data_dir: Path | None = None,
) -> bool:
    """Stop FlClash, restore backup_path (and optional database backup) atomically, and restart."""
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

    if db_backup_path is not None and data_dir is not None:
        db_backup = Path(db_backup_path)
        if db_backup.is_file():
            db_target = Path(data_dir) / "database.sqlite"
            try:
                atomic_write_profile(db_target, db_backup.read_bytes())
                logger.warning("Rolled back database %s from %s", db_target, db_backup)
            except OSError as exc:
                logger.error("Failed to restore database backup %s: %s", db_backup, exc)
        else:
            logger.warning("Database rollback backup file not found: %s", db_backup)

    started = start_flclash(flclash_exe, mixed_port)
    if not started:
        disable_system_proxy()
    return started
