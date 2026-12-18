"""Paths, port and the local API token.

Environment:
  JUSTWATTS_PORT            port of the local server (default 8765)
  JUSTWATTS_DATA            data dir for rides/, live/ and the token (default ~/.justwatts)
  JUSTWATTS_GARMIN_TOKENS   python-garminconnect token dir (default ~/.garminconnect)
  JUSTWATTS_TOKEN           API token for CLI callers (default: read from <data>/token)
  JUSTWATTS_APP             directory with the web UI (default: bundled app/)
  JUSTWATTS_GARMIN          off = Garmin disabled entirely (tests and dev servers). on = force enable.
                     Default: enabled only for the default data dir or when JUSTWATTS_GARMIN_TOKENS is set,
                     so a scratch server never reaches the real Garmin account by accident.
  JUSTWATTS_BLE             off = no Bluetooth (the server never imports bleak)

Older names are still read when the JUSTWATTS_* name is not set: OPENSPIN_* (before the rename to Just Watts), then HW_*.
An existing ~/.openspin data dir keeps being used while ~/.justwatts does not exist (never moved, so an older
server still running on it is not disturbed). A ~/.trainer-coach dir from earlier versions is moved on first start.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PORT = 8765
OPENSPIN_DATA = Path("~/.openspin").expanduser()
DEFAULT_DATA = Path("~/.justwatts").expanduser()
if not DEFAULT_DATA.exists() and OPENSPIN_DATA.is_dir():
    DEFAULT_DATA = OPENSPIN_DATA
LEGACY_DATA = Path("~/.trainer-coach").expanduser()


def env(name: str, default: str | None = None) -> str | None:
    """JUSTWATTS_<name>, falling back to the legacy OPENSPIN_<name> and HW_<name>."""
    for key in (f"JUSTWATTS_{name}", f"OPENSPIN_{name}", f"HW_{name}"):
        v = os.environ.get(key)
        if v is not None and v != "":
            return v
    return default


def _flag(name: str) -> str:
    return (env(name.removeprefix("JUSTWATTS_")) or "").strip().lower()


def migrate_legacy_data(new: Path | None = None, old: Path | None = None) -> bool:
    """Move the pre-rename data dir to the new default location once. Returns True if moved."""
    new, old = new or DEFAULT_DATA, old or LEGACY_DATA
    if new.exists() or not old.is_dir():
        return False
    import shutil
    new.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(old), str(new))
    return True


def _app_dir() -> Path:
    if env("APP"):
        return Path(env("APP")).resolve()
    here = Path(__file__).resolve().parent
    for cand in (here / "app", here.parent.parent / "app"):  # wheel install, then repo checkout
        if (cand / "index.html").exists():
            return cand
    return here.parent.parent / "app"


@dataclass
class Config:
    port: int = field(default_factory=lambda: int(env("PORT", str(DEFAULT_PORT))))
    data: Path = field(default_factory=lambda: Path(env("DATA") or DEFAULT_DATA).expanduser())
    garmin_tokens: Path = field(default_factory=lambda: Path(env("GARMIN_TOKENS", "~/.garminconnect")).expanduser())
    app: Path = field(default_factory=_app_dir)
    garmin: bool | None = None  # None = decide from env + data dir (see garmin_enabled)
    ble: bool | None = None
    debug_devices: bool | None = None  # device debug log (None = JUSTWATTS_DEBUG)

    def __post_init__(self):
        self.data, self.garmin_tokens, self.app = Path(self.data), Path(self.garmin_tokens), Path(self.app)

    @property
    def is_default_data(self) -> bool:
        try:
            return self.data.resolve() == DEFAULT_DATA.resolve()
        except OSError:
            return False

    @property
    def garmin_enabled(self) -> bool:
        if self.garmin is not None:
            return self.garmin
        f = _flag("JUSTWATTS_GARMIN")
        if f in ("off", "0", "false", "no"):
            return False
        if f in ("on", "1", "true", "yes"):
            return True
        return self.is_default_data or bool(env("GARMIN_TOKENS"))

    @property
    def debug_enabled(self) -> bool:
        if self.debug_devices is not None:
            return self.debug_devices
        from .devlog import enabled_by_env
        return enabled_by_env()

    @property
    def debug_dir(self) -> Path:
        """Device debug logs: local only, never served, uploaded or copied into rides."""
        return self.data / "debug"

    @property
    def ble_enabled(self) -> bool:
        if self.ble is not None:
            return self.ble
        return _flag("JUSTWATTS_BLE") not in ("off", "0", "false", "no")

    @property
    def rides(self) -> Path:
        return self.data / "rides"

    @property
    def live_dir(self) -> Path:
        """The ride in progress (engine.json + journal) and the event log."""
        d = self.data / "live"
        old = self.data / "coach"  # name used by earlier versions
        if not d.exists() and old.is_dir():
            try:
                old.rename(d)
            except OSError:
                return old
        return d

    @property
    def events_log(self) -> Path:
        return self.live_dir / "events.log"

    @property
    def token_file(self) -> Path:
        return self.data / "token"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def ensure_token(self) -> str:
        """Return the API token, creating it (mode 0600) on first run."""
        f = self.token_file
        if f.exists():
            tok = f.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        f.parent.mkdir(parents=True, exist_ok=True)
        tok = secrets.token_urlsafe(32)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
        return tok

    def read_token(self) -> str | None:
        if env("TOKEN"):
            return env("TOKEN").strip()
        try:
            return self.token_file.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
