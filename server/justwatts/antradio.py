"""ANT+ USB stick: one thread owns the stick, keeps a channel open per wanted sensor and reopens after any drop.

Channels: 0 heart rate, 1 power meter, 2 search (pairing). Each broadcast goes to `on_data(kind, page, now)`.
The stick opens only while something is wanted and closes again when nothing is, so other programs
(Garmin Express, Zwift) can have it back. Needs pyusb and a libusb backend (extra `justwatts[ant]`). The
ANT+ network key comes from the `openant` package, which carries it; this repo does not.

`transport` is injectable: tests pass a fake stick that speaks the same serial messages.
"""
from __future__ import annotations

import os
import queue
import threading
import time
from typing import Callable

from . import ant

CHANNELS = {"hr": 0, "power": 1, "scan": 2}
STICKS = ((0x0FCF, 0x1009), (0x0FCF, 0x1008))  # Garmin / Dynastream ANTUSB-m and ANTUSB2

STICK_HELP = {
    "nolib": "ANT+ needs pyusb and openant: pip install \"justwatts[ant]\"",
    "nobackend": "No libusb found for the ANT+ stick: pip install libusb-package (or install libusb).",
    "missing": "No ANT+ stick found. Plug it in.",
    "access": ("The ANT+ stick is there but cannot be opened. Close Garmin Express, Zwift or any other app using it. "
               "On Windows the stick needs the WinUSB driver (Zadig), see docs/ANT.md."),
}


class StickError(Exception):
    def __init__(self, state: str, detail: str = ""):
        super().__init__(f"{STICK_HELP.get(state, state)} {detail}".strip())
        self.state = state


def network_key() -> list[int]:
    try:
        from openant.devices import ANTPLUS_NETWORK_KEY
    except ImportError as e:  # noqa: F841
        raise StickError("nolib", "(openant is missing)") from None
    return list(ANTPLUS_NETWORK_KEY)


def _backends():
    """pyusb backends to try: libusb-1.0 (WinUSB, libusbK, Linux, macOS), then libusb0 (older Garmin driver)."""
    import usb.backend.libusb0
    import usb.backend.libusb1
    out = []
    try:
        import libusb_package  # bundles libusb-1.0 for Windows and macOS
        b = usb.backend.libusb1.get_backend(find_library=libusb_package.find_library)
        if b:
            out.append(b)
    except ImportError:
        pass
    for mod in (usb.backend.libusb1, usb.backend.libusb0):
        try:
            b = mod.get_backend()
        except Exception:  # noqa: BLE001
            b = None
        if b:
            out.append(b)
    return out


class UsbTransport:
    """The stick over pyusb: bulk endpoints of interface 0."""

    def __init__(self):
        self.dev = None
        self.ep_in = self.ep_out = None
        self.name = None

    def open(self) -> None:
        """Find the stick with each libusb backend in turn and open it with the first that can: the Garmin
        driver on Windows may be libusb0 (the libusb0 backend opens it) or WinUSB (libusb-1.0)."""
        try:
            import usb.core  # noqa: F401
        except ImportError:
            raise StickError("nolib", "(pyusb is missing)") from None
        backends = _backends()
        if not backends:
            raise StickError("nobackend")
        errors, seen = [], False
        for be in backends:
            for vid, pid in STICKS:
                try:
                    dev = usb.core.find(idVendor=vid, idProduct=pid, backend=be)
                except Exception:  # noqa: BLE001
                    dev = None
                if dev is None:
                    continue
                seen = True
                try:
                    self._claim(dev)
                except Exception as e:  # noqa: BLE001 - busy, wrong driver, permissions
                    errors.append(str(e))
                    continue
                self.dev, self.name = dev, "ANTUSB-m" if pid == 0x1009 else "ANTUSB2"
                return
        if not seen:
            raise StickError("missing")
        raise StickError("access", f"({errors[-1]})" if errors else "")

    def _claim(self, dev) -> None:
        import usb.util
        try:
            try:
                if dev.is_kernel_driver_active(0):
                    dev.detach_kernel_driver(0)
            except Exception:  # noqa: BLE001 - not implemented on Windows
                pass
            dev.set_configuration()
            intf = dev.get_active_configuration()[(0, 0)]
            self.ep_out = usb.util.find_descriptor(
                intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
            self.ep_in = usb.util.find_descriptor(
                intf, custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
            if self.ep_in is None or self.ep_out is None:
                raise OSError("no bulk endpoints")
            usb.util.claim_interface(dev, 0)
        except Exception:
            try:
                usb.util.dispose_resources(dev)
            except Exception:  # noqa: BLE001
                pass
            raise

    def read(self, timeout_ms: int) -> bytes:
        """Bytes from the stick, b'' on timeout. Raises OSError when the stick is gone."""
        import usb.core
        try:
            return bytes(self.ep_in.read(4096, timeout=timeout_ms))
        except usb.core.USBTimeoutError:
            return b""
        except usb.core.USBError as e:
            if getattr(e, "errno", None) in (110, 10060) or "timed out" in str(e).lower() or "timeout" in str(e).lower():
                return b""
            raise OSError(f"ANT+ stick read failed: {e}") from None

    def write(self, data: bytes) -> None:
        import usb.core
        try:
            self.ep_out.write(data, timeout=1000)
        except usb.core.USBError as e:
            raise OSError(f"ANT+ stick write failed: {e}") from None

    def close(self) -> None:
        if self.dev is None:
            return
        try:
            import usb.util
            try:
                usb.util.release_interface(self.dev, 0)
            except Exception:  # noqa: BLE001
                pass
            usb.util.dispose_resources(self.dev)
        except Exception:  # noqa: BLE001
            pass
        self.dev = None


class AntRadio:
    def __init__(self, on_data: Callable[[str, bytes, float], None], on_state: Callable[[str, str], None] | None = None,
                 transport: Callable[[], object] | None = None, log: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic, backoff: float = 1.0, key: list[int] | None = None,
                 trace: Callable[[str, bytes], None] | None = None):
        self.on_data = on_data
        self.trace = trace  # debug log: ("IN"|"OUT", serial frame)
        self.on_state = on_state or (lambda kind, state: None)
        self.make_transport = transport or UsbTransport
        self.log = log or (lambda m: None)
        self.clock = clock
        self.backoff = backoff
        self.key = key
        self.want: dict[str, tuple[int, int, int] | None] = {"hr": None, "power": None, "scan": None}
        self.stick_state = "off"     # off | opening | ok | missing | access | nobackend | nolib
        self.stick_error: str | None = None
        self.stick_name: str | None = None
        self.found: dict[str, dict] = {}   # scan results by address
        self.last_rx: dict[str, float] = {}
        self.stats = {"opens": 0, "drops": 0, "rx": 0, "bad": 0}
        self._changed = threading.Event()
        self._cmds: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._t = None                 # the open transport
        self._parser = ant.Parser()
        self._config: dict[int, tuple[int, int, int] | None] = {}
        self._open_ch: set[int] = set()
        self._closed_ev: dict[int, threading.Event] = {}
        self._resp: tuple[int, int, list] | None = None   # (channel, msg id, [code]) awaited by _cmd
        self._resp_ev = threading.Event()
        self._id_asked = 0.0   # last channel id request on the search channel (sticks without extended messages)

    # ---------- public (any thread) ----------
    def start(self) -> None:
        if self._thread:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, name="ant", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._changed.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(5)
        self._thread = None

    def set(self, kind: str, chan_id: tuple[int, int, int] | None) -> None:
        """Want a sensor on this kind's channel: (device type, device number, transmission type); None drops it."""
        with self._lock:
            self.want[kind] = chan_id
        self._changed.set()
        if chan_id is not None:
            self.start()

    def scan(self, kind: str, seconds: float) -> list[dict]:
        """Search for this kind's sensors for a while. A wildcard channel locks on the first one it hears, so
        sensors already paired (on their own channels) are listed too."""
        dev_type = ant.DEVICE_TYPES[kind]
        with self._lock:
            self.found = {}
        self.set("scan", (dev_type, 0, 0))
        t0 = self.clock()
        deadline = t0 + seconds
        try:
            while self.clock() < deadline:
                # a bad state left over from before the scan gets a moment to clear (stick just plugged in)
                if self.stick_state in ("missing", "access", "nobackend", "nolib") and self.clock() - t0 > 1.5:
                    break
                time.sleep(0.05)
        finally:
            self.set("scan", None)
        if self.stick_state in ("missing", "access", "nobackend", "nolib") and not self.found:
            raise StickError(self.stick_state, self.stick_error or "")
        with self._lock:
            return [d for d in self.found.values() if d["type"] == dev_type]

    def send_ack(self, kind: str, page: bytes) -> None:
        """Acknowledged data to a paired sensor (calibration request)."""
        self._cmds.put((CHANNELS[kind], bytes(page)))
        self._changed.set()

    def status(self) -> dict:
        return {"state": self.stick_state, "error": self.stick_error, "stick": self.stick_name}

    # ---------- the radio thread ----------
    def _wanted(self) -> dict[int, tuple[int, int, int] | None]:
        with self._lock:
            return {CHANNELS[k]: v for k, v in self.want.items()}

    def _set_stick(self, state: str, err: str | None = None) -> None:
        if state != self.stick_state or err != self.stick_error:
            self.stick_state, self.stick_error = state, err
            self.on_state("stick", state)

    def _run(self) -> None:
        tries = 0
        while self._running:
            want = self._wanted()
            if not any(want.values()):
                self._close()
                self._set_stick("off")
                self._changed.wait(1.0)
                self._changed.clear()
                continue
            if self._t is None:
                try:
                    self._open()
                    tries = 0
                except StickError as e:
                    self._close()
                    self._set_stick(e.state, str(e))
                    tries += 1
                    self._sleep(min(10.0, 1.0 * tries))
                    continue
                except Exception as e:  # noqa: BLE001
                    self._close()
                    self._set_stick("access", f"{STICK_HELP['access']} ({e})")
                    tries += 1
                    self._sleep(min(10.0, 1.0 * tries))
                    continue
            try:
                self._reconcile(want)
                self._send_cmds()
                self._pump(100)
            except OSError as e:  # the stick went away
                self.stats["drops"] += 1
                self.log(str(e))
                self._close()
                self._set_stick("missing", STICK_HELP["missing"])
                for k in ("hr", "power"):
                    self.on_state(k, "connecting")
                self._sleep(1.0)

    def _sleep(self, s: float) -> None:
        self._changed.wait(s * self.backoff)
        self._changed.clear()

    def _open(self) -> None:
        self._set_stick("opening")
        t = self.make_transport()
        t.open()
        self._t = t
        self.stick_name = getattr(t, "name", None)
        self._parser = ant.Parser()
        self._config, self._open_ch = {}, set()
        self._write(ant.message(ant.MSG_RESET, [0]))
        end = self.clock() + 1.0
        while self.clock() < end:  # startup message, if the stick sends one
            if any(m[0] == ant.MSG_STARTUP for m in self._read(100)):
                break
        key = self.key if self.key is not None else network_key()
        self._cmd(None, ant.MSG_NETWORK_KEY, [0] + key)
        self._cmd(None, ant.MSG_ENABLE_EXT, [0, 1])  # broadcasts carry the sender's device number
        self.stats["opens"] += 1
        self._set_stick("ok")
        self.log(f"ANT+ stick open ({self.stick_name or 'stick'})")

    def _close(self) -> None:
        t, self._t = self._t, None
        if t is not None:
            try:
                for ch in list(self._open_ch):
                    t.write(ant.message(ant.MSG_CLOSE, [ch]))
                t.write(ant.message(ant.MSG_RESET, [0]))
            except Exception:  # noqa: BLE001
                pass
            try:
                t.close()
            except Exception:  # noqa: BLE001
                pass
        self._config, self._open_ch = {}, set()

    def _write(self, data: bytes) -> None:
        if self.trace:
            self.trace("OUT", data)
        self._t.write(data)

    def _read(self, timeout_ms: int) -> list[tuple[int, bytes]]:
        data = self._t.read(timeout_ms)
        if not data:
            return []
        msgs = self._parser.feed(data)
        self.stats["bad"] = self._parser.bad
        if self.trace:
            for mid, p in msgs:
                self.trace("IN", ant.message(mid, p))
        return msgs

    def _pump(self, timeout_ms: int) -> None:
        for mid, p in self._read(timeout_ms):
            self._dispatch(mid, p)

    def _cmd(self, ch: int | None, mid: int, payload: list[int], timeout: float = 1.0) -> int | None:
        """Write a config message and wait for its channel response; returns the response code (0 = ok)."""
        box: list = []
        self._resp = (0 if ch is None else ch, mid, box)
        self._write(ant.message(mid, payload))
        end = self.clock() + timeout
        while not box and self.clock() < end:
            for m, p in self._read(50):
                self._dispatch(m, p)
        self._resp = None
        code = box[0] if box else None
        if code:
            self.log(f"ANT+ message 0x{mid:02x} on channel {ch} answered 0x{code:02x}")
        return code

    def _reconcile(self, want: dict[int, tuple[int, int, int] | None]) -> None:
        for ch, cid in want.items():
            if self._config.get(ch) == cid and (cid is None or ch in self._open_ch):
                continue
            if ch in self._config and self._config[ch] is not None:
                self._close_channel(ch)
            self._config[ch] = None
            if cid is None:
                continue
            dev_type, num, trans = cid
            self._cmd(ch, ant.MSG_ASSIGN, [ch, 0x00, 0])  # bidirectional receive, network 0
            self._cmd(ch, ant.MSG_CHANNEL_ID, [ch, num & 0xFF, num >> 8 & 0xFF, dev_type, trans])
            self._cmd(ch, ant.MSG_SEARCH_TIMEOUT, [ch, 0xFF])  # search until found
            self._cmd(ch, ant.MSG_PERIOD, [ch, *ant.PERIODS.get(dev_type, 8192).to_bytes(2, "little")])
            self._cmd(ch, ant.MSG_RF_FREQ, [ch, ant.RF_FREQ])
            code = self._cmd(ch, ant.MSG_OPEN, [ch])
            self._config[ch] = cid
            if code in (None, 0):
                self._open_ch.add(ch)
            kind = self._kind(ch)
            if kind in ("hr", "power"):
                self.on_state(kind, "connecting")

    def _close_channel(self, ch: int) -> None:
        if ch in self._open_ch:
            ev = self._closed_ev[ch] = threading.Event()
            self._cmd(ch, ant.MSG_CLOSE, [ch])
            end = self.clock() + 1.0
            while not ev.is_set() and self.clock() < end:
                self._pump(50)
            self._open_ch.discard(ch)
        self._cmd(ch, ant.MSG_UNASSIGN, [ch])
        self._config[ch] = None
        self.last_rx.pop(self._kind(ch), None)

    def _send_cmds(self) -> None:
        while True:
            try:
                ch, page = self._cmds.get_nowait()
            except queue.Empty:
                return
            if ch in self._open_ch:
                self._write(ant.message(ant.MSG_ACKNOWLEDGED, [ch, *page]))

    @staticmethod
    def _kind(ch: int) -> str:
        return {v: k for k, v in CHANNELS.items()}.get(ch, "?")

    def _found(self, num: int, dev_type: int, trans: int, page: bytes | None = None) -> None:
        if not num:
            return
        addr = ant.address(dev_type, num, trans)
        with self._lock:
            d = self.found.setdefault(addr, {"address": addr, "number": num, "type": dev_type, "trans": trans})
            if page:
                if dev_type == ant.POWER_TYPE and page[0] == ant.P_WHEEL_TORQUE:
                    d["wheel"] = True  # a trainer's own power broadcast: wheel torque, no crank cadence
                d.update(ant.common_page(dev_type, page))

    def _dispatch(self, mid: int, p: bytes) -> None:
        if mid == ant.MSG_CHANNEL_ID and len(p) >= 5:  # answer to a channel id request
            if self._kind(p[0]) == "scan":
                self._found(p[1] | p[2] << 8, p[3], p[4])
            return
        if mid == ant.MSG_CHANNEL_EVENT and len(p) >= 3:
            ch, what, code = p[0], p[1], p[2]
            if what != 0x01:  # a response to a config message
                r = self._resp
                if r and r[0] == ch and r[1] == what:
                    r[2].append(code)
                elif r and r[1] == what and what in (ant.MSG_NETWORK_KEY, ant.MSG_ENABLE_EXT):
                    r[2].append(code)
                return
            kind = self._kind(ch)
            if code == ant.EV_CHANNEL_CLOSED:
                self._open_ch.discard(ch)
                ev = self._closed_ev.pop(ch, None)
                if ev:
                    ev.set()
                elif self._config.get(ch) is not None:  # closed by the stick (search timed out): reopen
                    self._config[ch] = None
                    self.last_rx.pop(kind, None)
                    self.on_state(kind, "connecting")
            elif code == ant.EV_RX_FAIL_GO_TO_SEARCH:  # lost the sensor; the channel searches again by itself
                self.last_rx.pop(kind, None)
                self.on_state(kind, "connecting")
            elif code == ant.EV_TX_FAILED:
                self.log(f"ANT+ {kind}: acknowledged message not confirmed")
            return
        if mid in (ant.MSG_BROADCAST, ant.MSG_ACKNOWLEDGED) and len(p) >= 9:
            ch, page, now = p[0], bytes(p[1:9]), self.clock()
            kind = self._kind(ch)
            self.stats["rx"] += 1
            cid = ant.channel_id(p)
            if kind == "scan":
                if cid:
                    self._found(*cid, page=page)
                elif now - self._id_asked > 0.25:  # no extended data from this stick: ask who it is
                    self._id_asked = now
                    self._write(ant.message(ant.MSG_REQUEST, [ch, ant.MSG_CHANNEL_ID]))
                return
            if kind not in ("hr", "power"):
                return
            if kind not in self.last_rx:
                self.on_state(kind, "connected")
            self.last_rx[kind] = now
            self.on_data(kind, page, now)


def libusb_hint() -> str | None:
    """What is missing for USB access on this machine, if anything (for the docs and the status line)."""
    try:
        import usb  # noqa: F401
    except ImportError:
        return STICK_HELP["nolib"]
    try:
        return None if _backends() else STICK_HELP["nobackend"]
    except Exception as e:  # noqa: BLE001
        return f"{STICK_HELP['nobackend']} ({e})"


def enabled_by_env() -> bool:
    return (os.environ.get("JUSTWATTS_ANT", "on") or "on").lower() not in ("off", "0", "false", "no")
