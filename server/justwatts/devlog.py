"""Device debug log: every byte the trainer, sensors and ANT+ stick send (and what we send them), one line each.

Off unless asked for (`justwatts serve --debug-devices` or JUSTWATTS_DEBUG=devices). The files stay in the local data
dir (`<data>/debug/`): nothing uploads, serves or attaches them, and they are not copied into rides or the event log.
To share one, the rider sends the file themselves.

Line: `<wall clock> <monotonic s> <IN|OUT> <device> <channel> <hex>`
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path

MAX_BYTES = 50 * 1024 * 1024   # a new file past this
KEEP = 5                       # debug files kept (oldest removed)


class DeviceTrace:
    def __init__(self, folder: Path, max_bytes: int = MAX_BYTES, keep: int = KEEP, clock=time.monotonic):
        self.folder = Path(folder)
        self.max_bytes, self.keep, self.clock = max_bytes, keep, clock
        self._lock = threading.Lock()
        self._f = None
        self._size = 0
        self.path: Path | None = None
        self.lines = 0

    def _open(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.path = self.folder / f"devices-{stamp}.log"
        self._f = self.path.open("a", encoding="utf-8", buffering=1)
        self._size = 0
        old = sorted(self.folder.glob("devices-*.log"))
        for p in old[:-self.keep] if self.keep > 0 else []:
            try:
                p.unlink()
            except OSError:
                pass

    def write(self, direction: str, device: str, channel: str, data: bytes | bytearray) -> None:
        self._line(f"{direction:<3} {device} {channel} {bytes(data).hex()}")

    def note(self, text: str) -> None:
        """A plain line (connects, protocol picked) so the bytes can be read in context."""
        self._line(f"--- {text}")

    def _line(self, body: str) -> None:
        line = f"{datetime.now().isoformat(timespec='milliseconds')} {self.clock():.3f} {body}\n"
        with self._lock:
            try:
                if self._f is None or self._size > self.max_bytes:
                    if self._f:
                        self._f.close()
                    self._open()
                self._f.write(line)
                self._size += len(line)
                self.lines += 1
            except OSError:  # a full disk must not stop the ride
                pass

    def close(self) -> None:
        with self._lock:
            if self._f:
                self._f.close()
                self._f = None


def enabled_by_env() -> bool:
    import os
    v = (os.environ.get("JUSTWATTS_DEBUG") or "").strip().lower()
    return v in ("devices", "1", "on", "true", "yes", "all")
