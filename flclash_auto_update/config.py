"""Configuration loading, FlClash auto-discovery, state persistence, and URL redaction."""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger("flclash_auto_update")

DEFAULT_HEALTH_CHECK_URL = "https://www.gstatic.com/generate_204"
DEFAULT_MIXED_PORT = 7890
DEFAULT_USER_AGENT = "clash.meta"
DEFAULT_PREFERRED_GROUP = "🔰国外流量"
DEFAULT_PREFERRED_PATTERNS = [
    "Pro-日本-BGP-01",
    "Pro-日本-BGP",
    "日本",
    "JP",
]

_SENSITIVE_QUERY_KEYS = {
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "pwd",
    "auth",
    "sig",
    "signature",
    "sub",
    "ticket",
    "sid",
    "session",
    "access_token",
    "api_key",
    "apikey",
    "code",
}

_LONG_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{12,}$")


@dataclass
class AppConfig:
    """Runtime configuration for FlClash Auto Update."""

    tutorial_url: str = ""
    flclash_exe: Path = field(default_factory=lambda: Path("FlClash.exe"))
    flclash_data_dir: Path = field(default_factory=lambda: Path("."))
    profile_id: str = ""
    mixed_port: int = DEFAULT_MIXED_PORT
    health_check_url: str = DEFAULT_HEALTH_CHECK_URL
    health_check_timeout: float = 8.0
    health_check_retries: int = 2
    user_agent: str = DEFAULT_USER_AGENT
    allow_insecure_ip_tls: bool = False
    preferred_group: str = DEFAULT_PREFERRED_GROUP
    preferred_node_patterns: list[str] = field(
        default_factory=lambda: list(DEFAULT_PREFERRED_PATTERNS)
    )
    reorder_preferred_nodes: bool = True
    auto_select_preferred_node: bool = True
    auto_select_node_patterns: list[str] = field(default_factory=list)
    browser_channel: str = "auto"
    login_wait_seconds: int = 180
    backup_keep: int = 5
    daily_schedule_time: str = "09:00"
    launch_cooldown_minutes: int = 30
    watch_poll_seconds: float = 3.0
    watch_startup_grace_seconds: float = 8.0
    watch_update_on_new_day: bool = True
    relay_url: str = ""
    relay_secret_token: str = ""
    state_dir: Path = field(default_factory=lambda: Path("."))

    @property
    def profile_path(self) -> Path:
        """Full path to the active FlClash profile YAML file."""
        return self.flclash_data_dir / "profiles" / f"{self.profile_id}.yaml"

    @property
    def backup_dir(self) -> Path:
        """Directory used to store profile YAML backups."""
        return self.state_dir / "backups"

    @property
    def browser_profile_dir(self) -> Path:
        """Directory for the isolated Playwright persistent browser profile."""
        return self.state_dir / "browser-profile"

    @property
    def lock_path(self) -> Path:
        """Single-instance lock file path."""
        return self.state_dir / "updater.lock"


def _default_state_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "FlClashAutoUpdate"
    return Path.home() / ".flclash-auto-update"


def _discover_flclash_data_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "com.follow" / "clash"
    return Path.home() / "AppData" / "Roaming" / "com.follow" / "clash"


def _parse_registry_exe_command(command: str) -> Path | None:
    """Extract executable path from a Windows shell open command string."""
    cmd = command.strip()
    if not cmd:
        return None
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        if end > 1:
            candidate = Path(cmd[1:end])
            if candidate.exists():
                return candidate
    else:
        token = cmd.split()[0]
        candidate = Path(token)
        if candidate.exists():
            return candidate
    return None


def _discover_flclash_exe() -> Path | None:
    """Auto-discover FlClash.exe via HKCU URI registration or common install directories."""
    if os.name == "nt":
        try:
            import winreg

            for key_path in (
                r"Software\Classes\flclash\shell\open\command",
                r"Software\Classes\clash\shell\open\command",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                        value, _ = winreg.QueryValueEx(key, "")
                    if isinstance(value, str):
                        exe = _parse_registry_exe_command(value)
                        if exe is not None:
                            return exe
                except OSError:
                    continue
        except ImportError:
            pass

    candidates: list[Path] = []
    for env_var, subpaths in (
        ("ProgramFiles", [("FlClash", "FlClash.exe")]),
        ("ProgramFiles(x86)", [("FlClash", "FlClash.exe")]),
        (
            "LOCALAPPDATA",
            [("Programs", "FlClash", "FlClash.exe"), ("FlClash", "FlClash.exe")],
        ),
    ):
        base = os.environ.get(env_var)
        if base:
            for parts in subpaths:
                candidates.append(Path(base).joinpath(*parts))

    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _load_flutter_config(data_dir: Path) -> dict[str, Any] | None:
    """Safely load and parse flutter.config from FlClash's shared_preferences.json."""
    prefs_path = Path(data_dir) / "shared_preferences.json"
    try:
        if not prefs_path.is_file():
            return None
        raw = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Failed to read shared_preferences.json: %s", exc)
        return None

    if not isinstance(raw, dict):
        return None

    flutter_cfg = raw.get("flutter.config")
    if isinstance(flutter_cfg, str):
        try:
            cfg_obj = json.loads(flutter_cfg)
        except json.JSONDecodeError:
            return None
    elif isinstance(flutter_cfg, dict):
        cfg_obj = flutter_cfg
    else:
        return None

    return cfg_obj if isinstance(cfg_obj, dict) else None


def _read_shared_preferences(data_dir: Path) -> tuple[str | None, int | None]:
    """Read currentProfileId and mixed-port from FlClash's shared_preferences.json."""
    cfg_obj = _load_flutter_config(data_dir)
    if cfg_obj is None:
        return None, None

    profile_id: str | None = None
    raw_id = cfg_obj.get("currentProfileId")
    if raw_id is not None and str(raw_id).strip():
        profile_id = str(raw_id).strip()

    mixed_port: int | None = None
    patch_cfg = cfg_obj.get("patchClashConfig")
    port_val: Any = None
    if isinstance(patch_cfg, dict):
        port_val = patch_cfg.get("mixed-port") or patch_cfg.get("mixedPort")
    if port_val is None:
        port_val = cfg_obj.get("mixed-port") or cfg_obj.get("mixedPort")
    if port_val is not None:
        try:
            parsed_port = int(port_val)
            if 1 <= parsed_port <= 65535:
                mixed_port = parsed_port
        except (TypeError, ValueError):
            pass

    return profile_id, mixed_port


def read_flclash_auto_run(data_dir: Path) -> bool | None:
    """Read appSettingProps.autoRun from FlClash's shared_preferences.json (read-only)."""
    cfg_obj = _load_flutter_config(data_dir)
    if cfg_obj is None:
        return None
    app_settings = cfg_obj.get("appSettingProps")
    if not isinstance(app_settings, dict):
        return None
    auto_run = app_settings.get("autoRun")
    if isinstance(auto_run, bool):
        return auto_run
    return None


def _open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite database strictly in read-only mode."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def _discover_single_profile_id(data_dir: Path) -> str | None:
    """Fallback: read profile ID from database.sqlite if exactly one profile exists."""
    db_path = data_dir / "database.sqlite"
    if not db_path.is_file():
        return None
    try:
        conn = _open_sqlite_readonly(db_path)
        try:
            cur = conn.execute("PRAGMA table_info(profiles)")
            columns = {row[1] for row in cur.fetchall()}
            if "id" not in columns:
                return None
            rows = conn.execute("SELECT id FROM profiles LIMIT 2").fetchall()
            if len(rows) == 1 and rows[0][0] is not None:
                return str(rows[0][0]).strip()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Read-only SQLite profile discovery failed: %s", exc)
    return None


def read_current_profile_url(data_dir: Path, profile_id: str) -> str | None:
    """Strictly read-only lookup of a profile's subscription URL from database.sqlite."""
    if not profile_id:
        return None
    db_path = Path(data_dir) / "database.sqlite"
    if not db_path.is_file():
        return None
    try:
        conn = _open_sqlite_readonly(db_path)
        try:
            cur = conn.execute("PRAGMA table_info(profiles)")
            columns = {row[1] for row in cur.fetchall()}
            if "id" not in columns or "url" not in columns:
                return None
            row = conn.execute(
                "SELECT url FROM profiles WHERE CAST(id AS TEXT) = ? LIMIT 1",
                (str(profile_id),),
            ).fetchone()
            if row and row[0]:
                url = str(row[0]).strip()
                if url.startswith(("http://", "https://")):
                    return url
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("Read-only SQLite URL lookup failed: %s", exc)
    return None


def _resolve_config_path(config_path: Path | None) -> Path | None:
    if config_path is not None:
        p = Path(config_path).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Config file not found: {p}")
        return p

    repo_default = Path(__file__).resolve().parent.parent / "config.json"
    if repo_default.is_file():
        return repo_default

    local_default = _default_state_dir() / "config.json"
    if local_default.is_file():
        return local_default

    return None


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load AppConfig from config.json (if present) and auto-discover FlClash settings."""
    resolved = _resolve_config_path(config_path)
    data: dict[str, Any] = {}
    if resolved is not None:
        loaded = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"Config file must contain a JSON object: {resolved}")
        data = loaded

    raw_data_dir = str(data.get("flclash_data_dir") or "").strip()
    flclash_data_dir = (
        Path(os.path.expandvars(raw_data_dir)).expanduser()
        if raw_data_dir
        else _discover_flclash_data_dir()
    )

    raw_exe = str(data.get("flclash_exe") or "").strip()
    if raw_exe:
        flclash_exe = Path(os.path.expandvars(raw_exe)).expanduser()
    else:
        discovered_exe = _discover_flclash_exe()
        flclash_exe = discovered_exe if discovered_exe is not None else Path("FlClash.exe")

    discovered_profile_id, discovered_port = _read_shared_preferences(flclash_data_dir)
    if not discovered_profile_id:
        discovered_profile_id = _discover_single_profile_id(flclash_data_dir)

    raw_profile_id = str(data.get("profile_id") or "").strip()
    profile_id = raw_profile_id or (discovered_profile_id or "")

    raw_port = data.get("mixed_port")
    mixed_port = 0
    if raw_port is not None and str(raw_port).strip() != "":
        try:
            mixed_port = int(raw_port)
        except (TypeError, ValueError):
            mixed_port = 0
    if not (1 <= mixed_port <= 65535):
        mixed_port = discovered_port or DEFAULT_MIXED_PORT

    raw_state_dir = str(data.get("state_dir") or "").strip()
    state_dir = (
        Path(os.path.expandvars(raw_state_dir)).expanduser()
        if raw_state_dir
        else _default_state_dir()
    )

    raw_patterns = data.get("preferred_node_patterns")
    if isinstance(raw_patterns, list):
        preferred_node_patterns = [str(p) for p in raw_patterns if str(p).strip()]
    else:
        preferred_node_patterns = list(DEFAULT_PREFERRED_PATTERNS)

    raw_select_patterns = data.get("auto_select_node_patterns")
    if isinstance(raw_select_patterns, list):
        auto_select_node_patterns = [
            str(p) for p in raw_select_patterns if str(p).strip()
        ]
    else:
        auto_select_node_patterns = []

    return AppConfig(
        tutorial_url=str(data.get("tutorial_url") or "").strip(),
        flclash_exe=flclash_exe,
        flclash_data_dir=flclash_data_dir,
        profile_id=profile_id,
        mixed_port=mixed_port,
        health_check_url=str(data.get("health_check_url") or DEFAULT_HEALTH_CHECK_URL).strip(),
        health_check_timeout=float(data.get("health_check_timeout", 8.0)),
        health_check_retries=max(1, int(data.get("health_check_retries", 2))),
        user_agent=str(data.get("user_agent") or DEFAULT_USER_AGENT).strip(),
        allow_insecure_ip_tls=bool(data.get("allow_insecure_ip_tls", False)),
        preferred_group=str(data.get("preferred_group", DEFAULT_PREFERRED_GROUP)),
        preferred_node_patterns=preferred_node_patterns,
        reorder_preferred_nodes=bool(data.get("reorder_preferred_nodes", True)),
        auto_select_preferred_node=bool(data.get("auto_select_preferred_node", True)),
        auto_select_node_patterns=auto_select_node_patterns,
        browser_channel=str(data.get("browser_channel") or "auto").strip(),
        login_wait_seconds=max(10, int(data.get("login_wait_seconds", 180))),
        backup_keep=max(1, int(data.get("backup_keep", 5))),
        daily_schedule_time=str(data.get("daily_schedule_time") or "09:00").strip(),
        launch_cooldown_minutes=max(0, int(data.get("launch_cooldown_minutes", 30))),
        watch_poll_seconds=max(0.5, float(data.get("watch_poll_seconds", 3.0))),
        watch_startup_grace_seconds=max(
            0.0, float(data.get("watch_startup_grace_seconds", 8.0))
        ),
        watch_update_on_new_day=bool(data.get("watch_update_on_new_day", True)),
        relay_url=str(data.get("relay_url") or "").strip().rstrip("/"),
        relay_secret_token=str(data.get("relay_secret_token") or "").strip(),
        state_dir=state_dir,
    )


def load_state(state_dir: Path) -> dict[str, Any]:
    """Load state.json from state_dir, returning an empty dict if missing or invalid."""
    state_path = Path(state_dir) / "state.json"
    if not state_path.is_file():
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to load state file %s: %s", state_path, exc)
        return {}


def save_state(state_dir: Path, data: dict[str, Any]) -> None:
    """Atomically write state.json inside state_dir."""
    target_dir = Path(state_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    state_path = target_dir / "state.json"
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(
        prefix=".state_", suffix=".tmp", dir=str(target_dir)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, state_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _is_ipv4_address(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
        return True
    except ValueError:
        return False


def redact_url(url: str) -> str:
    """Redact sensitive tokens, credentials, and raw IPv4 hosts from a URL for safe logging."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"

    if not parts.scheme or not parts.netloc:
        return "<redacted>"

    host = parts.hostname or ""
    if host and _is_ipv4_address(host):
        redacted_host = "<ipv4>"
    else:
        redacted_host = host

    netloc = redacted_host
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    if parts.username is not None or parts.password is not None:
        netloc = f"<redacted>@{netloc}"

    segments = parts.path.split("/")
    redacted_segments = [
        "<redacted>" if len(seg) >= 12 else seg for seg in segments
    ]
    redacted_path = "/".join(redacted_segments)

    redacted_query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        encoded_pairs: list[str] = []
        for k, v in pairs:
            ek = urlencode({k: ""})[:-1]
            if k.lower() in _SENSITIVE_QUERY_KEYS or _LONG_TOKEN_RE.match(v):
                encoded_pairs.append(f"{ek}=<redacted>")
            else:
                encoded_pairs.append(urlencode([(k, v)]))
        redacted_query = "&".join(encoded_pairs)

    return urlunsplit((parts.scheme, netloc, redacted_path, redacted_query, ""))
