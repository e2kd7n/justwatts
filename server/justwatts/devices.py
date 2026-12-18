"""Device hub: the server owns the trainer, power meter and HR strap, so a page reload never drops them.

Bluetooth runs in its own asyncio thread via `bleak`. ANT+ sensors (power meter, HR strap) go through a
USB stick in its own thread (`antradio.py`, optional extra [ant]). The hub remembers the last devices in
<data>/devices.json and reconnects to them at startup and after any drop, forever, until the user
disconnects. Set JUSTWATTS_BLE=off / JUSTWATTS_ANT=off to disable either radio (tests do).

Sources: the trainer, the power meter and the strap each keep their own latest values. For power,
cadence and HR the hub picks one source (the rider's choice in settings `src`, falling back to any other
source that is still sending) and writes it into `r`, the readings the engine shows and records.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import ant as antp
from . import ftms
from .antradio import AntRadio, StickError
from .antradio import enabled_by_env as ant_enabled_by_env

# what each reading can come from, in "auto" order, and how long a value stays fresh
FIELDS = {"power": (("trainer", "power"), 3.0), "cadence": (("power", "trainer"), 3.0), "hr": (("hr", "trainer"), 5.0)}
SOURCE_LABEL = {"trainer": "Trainer", "power": "Power meter", "hr": "Heart rate"}


def _has_char(client: Any, uuid: str) -> bool:
    """Whether the connected client's services list the characteristic (True when it can't tell)."""
    try:
        return any(str(ch.uuid).lower() == uuid for svc in client.services for ch in svc.characteristics)
    except Exception:  # noqa: BLE001 - no services list to look at: assume it is there
        return True


def ble_enabled_by_env() -> bool:
    from .config import env
    return (env("BLE", "on") or "on").lower() not in ("off", "0", "false", "no")


class HRNotReady(Exception):
    """The strap is connected but does not offer the heart rate service yet."""


class ShifterLocked(Exception):
    """A Zwift Ride on newer firmware hides its service until the Zwift app unlocks it (for about a day)."""


SHIFTER_LOCKED = ("Zwift Ride locked. Open the Zwift app (free login), pair the Ride there, close Zwift, "
                  "then it connects here for about 24 hours.")
KINDS = ("trainer", "hr", "shifter", "power", "fan")
# smart bikes: ridden as trainers (FTMS, or Tacx FE-C); their own shift buttons aren't read (Zwift Ride's are,
# as shifters). Not tested on any of them: the scan says so.
SMART_BIKE = re.compile(r"KICKR ?BIKE|NEO ?BIKE|\bSB20\b|STAGES ?BIKE|ZWIFT ?RIDE", re.I)


class Readings:
    def __init__(self):
        self.power = 0.0
        self.cadence = 0.0
        self.speed = 0.0
        self.hr = 0
        self.last = 0.0      # monotonic time of the last trainer data
        self.hr_last = 0.0   # monotonic time of the last HR value
        self.hr_src: str | None = None  # strap name, 'hub' (trainer relayed), 'sim', or None


class DeviceHub:
    def __init__(self, store: Path | None = None, ble_enabled: bool | None = None, ble: Any = None,
                 clock: Callable[[], float] = time.monotonic, log: Callable[[str], None] | None = None,
                 backoff: float = 1.0, cp_timeout: float = 1.5, ant_enabled: bool | None = None,
                 ant_transport: Callable[[], Any] | None = None, trace: Any = None):
        self.store = store
        # the rider's own names for devices, by address (kept in devices.json; shown everywhere, recorded with rides)
        self.names: dict[str, str] = {str(k): str(v) for k, v in ((self._load().get("names") or {}).items()) if v}
        # makers seen on ANT+ common pages, by address (kept, so a scan can name a device before its page comes round)
        self.makers: dict[str, int] = {str(k): int(v) for k, v in ((self._load().get("makers") or {}).items())
                                       if isinstance(v, int)}
        self.battery: dict[str, dict] = {}  # kind -> {"status", "volts", "pct", "at"} as the device last reported it
        self.trace = trace  # DeviceTrace: every byte in and out, local file (--debug-devices or the Settings switch)
        self.trace_forced = False  # on from the command line: the page cannot turn it off
        self.ble_enabled = ble_enabled_by_env() if ble_enabled is None else ble_enabled
        self._ble = ble  # injectable module with BleakClient / BleakScanner (tests pass a fake)
        self.clock = clock
        say = log or (lambda m: None)

        def log_(m):  # the hub's own messages go in the debug log too, so the bytes read in context
            tr = self.trace
            if tr is not None:
                tr.note(m)
            say(m)
        self.log = log_
        self.r = Readings()
        # each source's latest values and when they came: {"v": {field: value}, "t": {field: time}}
        self.src: dict[str, dict] = {k: {"v": {}, "t": {}} for k in ("trainer", "power", "hr")}
        self.used: dict[str, str | None] = {"power": None, "cadence": None, "hr": None}  # where each reading comes from now
        self.settings: Callable[[], dict] = lambda: {}  # the server hands over its settings (the rider's `src` picks)
        self.mode = "none"  # none | wait | ble | sim
        self.sim_w = None  # simulated rider power; None follows the target
        self.trainer: dict | None = None  # {address, name}
        self.hr: dict | None = None
        self.hr_connected = False
        self.hr_state: str | None = None  # connecting | waiting_heartbeat | connected
        self.shifter: dict | None = None  # Zwift Ride (left controller)
        self.shifter_state: str | None = None  # connecting | connected | locked
        self.fan: dict | None = None  # Wahoo KICKR Headwind
        self.fan_state: str | None = None
        self.fan_info: dict = {}  # what the fan last reported: {"speed": %, "mode"}
        self._fan_want: int | None = None  # wanted speed %, 0 = off; set by the ride engine or by hand
        self._fan_sent: int | None = None
        self._fclient = None
        self.power: dict | None = None  # power meter {address, name, transport?}
        self.power_state: str | None = None  # connecting | connected
        self.ant_enabled = ant_enabled_by_env() if ant_enabled is None else ant_enabled
        self._ant_transport = ant_transport
        self._radio: AntRadio | None = None
        self._decoders: dict[str, Any] = {}
        self._crank = ftms.CrankCadence()
        self.calibration: dict | None = None  # last power meter zero offset request and its answer
        self.spindown: dict | None = None  # trainer spin-down: {"state", "target_kmh"?, "time_ms"?, "at"}
        self.tproto: str | None = None  # trainer protocol: ftms | wahoo (KICKR before FTMS) | cps (power only, no control)
        self._wahoo_rider: bytes | None = None  # last simulation setup sent to a Wahoo trainer
        self._wahoo_wait: tuple[int, asyncio.Future] | None = None  # (opcode, its answer) while a command must settle first
        self._fec_wind: bytes | None = None     # last wind page sent to a Tacx FE-C trainer
        self._tcrank, self._twheel = ftms.CrankCadence(), ftms.WheelSpeed()
        self.gear = ftms.NEUTRAL_GEAR   # virtual gear, applied to grade commands
        self.shift_net = 0              # shifter presses while not riding by grade: the engine turns them into +/-
        self._held = 0                  # Zwift Ride buttons held in the last report
        self.error: str | None = None
        self._want: dict | None = None
        self._sent: str | None = None
        self._busy = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._tclient = None
        self._hclient = None
        self._sclient = None
        self._pclient = None
        self._wanted = {"trainer": False, "hr": False, "shifter": False, "power": False, "fan": False}
        self._tasks: dict[str, asyncio.Task] = {}
        self._started = False
        self._dormant: dict[str, dict] = {}  # remembered devices whose radio is off: kept in devices.json, not used
        self.backoff = backoff        # scales every reconnect/retry delay (tests use a tiny value)
        self.cp_timeout = cp_timeout  # seconds to wait for a control point indication
        self.reassert_s = 10.0        # resend the current target this often: heals lost or misreported writes
        self._sent_at = 0.0
        self._cp_pending: tuple[int, asyncio.Event, list] | None = None
        self._drop_events: dict[str, asyncio.Event] = {}
        self.stats = {"connects": 0, "drops": 0, "cp_writes": 0, "cp_retries": 0, "cp_failures": 0,
                      "cp_no_indication": 0, "cp_rejected": 0, "stale_events": 0, "reasserts": 0}

    # ---------- lifecycle ----------
    def ble_module(self):
        if self._ble is None:
            if not self.ble_enabled:
                raise RuntimeError("Bluetooth is disabled (JUSTWATTS_BLE=off)")
            try:
                import bleak
            except ImportError as e:
                raise RuntimeError("bleak not installed: pip install 'justwatts[ble]'") from e
            self._ble = bleak
        return self._ble

    def start(self) -> None:
        """Start the BLE thread and reconnect to remembered devices (ANT+ ones through the stick)."""
        if self._started or (not self.ble_enabled and not self.ant_enabled):
            return
        self._started = True
        if self.ble_enabled:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, name="ble", daemon=True)
            self._thread.start()
        saved = self._load()
        for kind in KINDS:
            info = saved.get(kind)
            if not info:
                continue
            is_ant = self._is_ant(info)
            if (is_ant and not self.ant_enabled) or (not is_ant and not self.ble_enabled):
                self._dormant[kind] = info  # e.g. --no-ble: forget nothing, connect nothing
                continue
            setattr(self, kind, info)
            self._wanted[kind] = True
            self._set_state(kind, "connecting")
            if is_ant:
                self._ant_want(kind)
            else:
                self._spawn(kind)

    def set_trace(self, trace: Any) -> None:
        """Turn the device debug log on (a DeviceTrace) or off (None)."""
        old, self.trace = self.trace, trace
        if old is not None and old is not trace:
            old.close()

    def stop(self) -> None:
        if self._radio:
            self._radio.stop()
        if self.trace is not None:
            self.trace.close()
        if self._loop:
            async def close():
                for t in list(self._tasks.values()):
                    t.cancel()
                self._tasks.clear()
                f = self._fclient
                try:  # the Headwind keeps blowing after a disconnect: turn it off on the way out
                    if f is not None and f.is_connected and self._fan_sent:
                        await asyncio.wait_for(f.write_gatt_char(ftms.HEADWIND_CTRL, ftms.HEADWIND_OFF, response=False), 2)
                except Exception:  # noqa: BLE001
                    pass
                for c in (self._tclient, self._hclient, self._sclient, self._pclient, self._fclient):
                    try:
                        if c is not None:
                            await c.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                asyncio.run_coroutine_threadsafe(close(), self._loop).result(5)
            except Exception:  # noqa: BLE001
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread = None
            self._loop = None
        self._started = False

    def _run(self, coro, timeout: float):
        if not self._loop:
            raise RuntimeError("Bluetooth is disabled (JUSTWATTS_BLE=off)" if not self.ble_enabled else "BLE thread not started")
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    # ---------- persistence ----------
    def _load(self) -> dict:
        try:
            return json.loads(self.store.read_text(encoding="utf-8")) if self.store else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        if not self.store:
            return
        self.store.parent.mkdir(parents=True, exist_ok=True)
        data = {k: getattr(self, k) if self._wanted[k] else self._dormant.get(k) for k in KINDS}
        data["names"] = self.names
        data["makers"] = self.makers
        tmp = self.store.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.store)

    # ---------- public API (called from HTTP threads) ----------
    def status(self) -> dict:
        now = self.clock()
        hr_on = bool(self.r.hr_src) and now - self.r.hr_last < 5
        return {"trainer": self.mode, "trainer_name": (self.trainer or {}).get("name") if self.mode != "sim" else "Simulated",
                "trainer_address": (self.trainer or {}).get("address"),
                "trainer_protocol": self.tproto if self.mode == "ble" else None,
                "debug_log": str(self.trace.folder) if self.trace is not None else None,
                "debug_forced": self.trace_forced,
                "trainer_control": self.tproto != "cps" if self.mode == "ble" else None,
                "hr": self.r.hr_src if hr_on else None, "hr_name": (self.hr or {}).get("name"),
                "hr_connected": self.hr_connected, "hr_waiting": bool(self.r.hr_src) and not hr_on,
                "hr_state": self.hr_state if self.hr else None, "sim_w": self.sim_w,
                "hr_transport": self._transport(self.hr) if self._wanted["hr"] else None,
                "shifter_name": (self.shifter or {}).get("name") if self._wanted["shifter"] else None,
                "shifter_state": self.shifter_state if self._wanted["shifter"] else None,
                "fan_name": (self.fan or {}).get("name") if self._wanted["fan"] else None,
                "fan_state": self.fan_state if self._wanted["fan"] else None,
                "fan": {**self.fan_info, "want": self._fan_want} if self._wanted["fan"] else None,
                "power_name": (self.power or {}).get("name") if self._wanted["power"] else None,
                "power_state": self.power_state if self._wanted["power"] else None,
                "power_transport": self._transport(self.power) if self._wanted["power"] else None,
                "sources": self.sources(), "calibration": self.calibration, "spindown": self.spindown,
                "battery": {k: v for k, v in self.battery.items() if self._wanted.get(k)},
                "device_names": {k: (getattr(self, k) or {}).get("device_name") or (getattr(self, k) or {}).get("name")
                                 for k in KINDS if self._wanted[k] and getattr(self, k)},
                "ant": self._radio.status() if self._radio else {"state": "off", "error": None, "stick": None},
                "ant_enabled": self.ant_enabled,
                "gear": self.gear, "ble": self.ble_enabled, "error": self.error}

    def sources(self) -> dict:
        """What each connected source sends now, which one each reading uses, and the rider's picks."""
        now = self.clock()
        out = []
        for sid, live in (("trainer", self.mode in ("ble", "wait")), ("power", self._wanted["power"]), ("hr", self._wanted["hr"])):
            if not live:
                continue
            info = {"trainer": self.trainer, "power": self.power, "hr": self.hr}[sid] or {}
            st = self.src[sid]
            vals = {}
            for f, v in st["v"].items():
                win = FIELDS[f][1] if f in FIELDS else 3.0
                fresh = now - st["t"].get(f, -1e9) < win
                vals[f] = None if not fresh else round(v, 1) if f == "speed" else round(v)
            state = {"trainer": "connected" if self.mode == "ble" else "connecting", "power": self.power_state,
                     "hr": self.hr_state}[sid]
            out.append({"id": sid, "label": SOURCE_LABEL[sid], "name": info.get("name"),
                        "transport": self._transport(info) if info else "ble", "state": state, "values": vals})
        picks = self.picks()
        return {"list": out, "used": dict(self.used), "pick": picks,
                "fallback": {f: picks[f] != "auto" and self.used.get(f) not in (None, picks[f]) for f in FIELDS}}

    def source_name(self, sid: str) -> str:
        """'Zwift Hub', 'ANT+ power meter 12345 (ANT+)': a source as the ride's sensor list shows it."""
        if sid == "trainer" and self.mode == "sim":
            return "Simulated"
        info = {"trainer": self.trainer, "power": self.power, "hr": self.hr}.get(sid) or {}
        name = info.get("name") or SOURCE_LABEL.get(sid, sid)
        return f"{name} (ANT+)" if self._is_ant(info) and "ANT+" not in name else name

    def picks(self) -> dict:
        """The rider's source per reading: 'auto' or a source id (settings `src`)."""
        try:
            raw = (self.settings() or {}).get("src") or {}
        except Exception:  # noqa: BLE001
            raw = {}
        return {f: raw.get(f) if raw.get(f) in FIELDS[f][0] else "auto" for f in FIELDS}

    def scan(self, kind: str = "trainer", timeout: float = 5.0) -> list[dict]:
        """Nearby devices, under the rider's own names where they gave one (`device_name` keeps the device's)."""
        out = self._scan_any(kind, timeout)
        for d in out:
            own = self.names.get(d.get("address"))
            if own:
                d["device_name"], d["name"] = d.get("name"), own
        return out

    def _scan_any(self, kind: str = "trainer", timeout: float = 5.0) -> list[dict]:
        """Nearby devices of this kind. Heart rate and power list Bluetooth and ANT+ sensors together;
        if one radio fails the other's results still come back (the failure is in `scan_errors`)."""
        self.scan_errors: list[str] = []
        if kind not in ("hr", "power"):
            return self._scan_ble(kind, timeout)
        results: dict[str, list] = {}

        def ant_scan():
            try:
                results["ant"] = self._scan_ant(kind, timeout)
            except Exception as e:  # noqa: BLE001
                results["ant_err"] = str(e)
        t = None
        if self.ant_enabled:
            t = threading.Thread(target=ant_scan, name="ant-scan", daemon=True)
            t.start()
        ble_err = None
        out: list[dict] = []
        if self.ble_enabled:
            try:
                out += self._scan_ble(kind, timeout)
            except Exception as e:  # noqa: BLE001
                ble_err = str(e) or type(e).__name__
        if t:
            t.join(timeout + 10)
        out += results.get("ant", [])
        if ble_err:
            self.scan_errors.append(f"Bluetooth: {ble_err}")
        if results.get("ant_err"):
            self.scan_errors.append(f"ANT+: {results['ant_err']}")
        if not out and self.scan_errors and (not self.ble_enabled or ble_err) and (not self.ant_enabled or results.get("ant_err")):
            raise RuntimeError("; ".join(self.scan_errors))
        return out

    def _scan_ble(self, kind: str, timeout: float) -> list[dict]:
        svc = {"trainer": ftms.FTMS_SERVICE, "hr": ftms.HR_SERVICE, "power": ftms.CPS_SERVICE,
               "fan": ftms.HEADWIND_SERVICE}.get(kind)
        ble = self.ble_module()

        def is_left_ride(adv, uuids) -> bool:
            mfr = (getattr(adv, "manufacturer_data", None) or {}).get(ftms.ZWIFT_MANUFACTURER_ID)
            if mfr:
                return mfr[0] == ftms.ZWIFT_RIDE_LEFT  # the right controller reports through the left one
            return ftms.ZWIFT_RIDE_SERVICE in uuids  # no manufacturer data on this OS: list it anyway

        async def go():
            found = await ble.BleakScanner.discover(timeout=timeout, return_adv=True)
            out = []
            for dev, adv in found.values():
                uuids = [u.lower() for u in (adv.service_uuids or [])]
                name = dev.name or adv.local_name or ""
                note = None
                if kind == "trainer" and svc not in uuids:
                    # trainers before FTMS: a KICKR (Wahoo control in its Cycling Power service), or power only
                    if ftms.TACX_SERVICE in uuids:
                        note = "Tacx FE-C"
                    elif ftms.CPS_SERVICE in uuids or name.upper().startswith(("KICKR", "WAHOO KICKR")):
                        note = "Wahoo or power only" if ftms.CPS_SERVICE in uuids else "Wahoo"
                    else:
                        continue
                elif kind == "trainer":
                    note = "FTMS"
                if kind == "trainer" and note and SMART_BIKE.search(name):
                    note += " · smart bike (untested)"
                elif kind == "fan" and svc not in uuids:
                    if not name.upper().startswith(("HEADWIND", "KICKR HEADWIND")):
                        continue  # the Headwind may advertise by name only
                    note = "Headwind"
                if (is_left_ride(adv, uuids) if kind == "shifter" else (svc in uuids or note)):
                    d = {"address": dev.address, "name": name or dev.address,
                         "rssi": getattr(adv, "rssi", None)}
                    if note:
                        d["note"] = note
                    if kind in ("hr", "power"):
                        d["transport"] = "ble"
                    out.append(d)
                if self.trace is not None:
                    self.trace.note(f"scan {kind}: {dev.address} {name!r} rssi={getattr(adv, 'rssi', None)} "
                                    f"services={sorted(uuids)} kept={bool(out) and out[-1]['address'] == dev.address}")
            return sorted(out, key=lambda d: -(d["rssi"] or -999))
        return self._run(go(), timeout + 10)

    def _scan_ant(self, kind: str, timeout: float) -> list[dict]:
        """ANT+ devices nearby, named by maker where known (seen in this scan or remembered from a connection);
        a power broadcast with wheel-torque pages is a trainer's own, flagged so it isn't taken for a meter."""
        found = self._ant().scan(kind, timeout)
        out = []
        for d in sorted(found, key=lambda d: (bool(d.get("wheel")), d["number"])):
            if "maker" in d:
                self.makers[d["address"]] = d["maker"]
            maker = antp.maker_name(self.makers.get(d["address"]))
            if kind == "hr":
                name = f"{maker} heart rate {d['number']}" if maker else f"ANT+ heart rate {d['number']}"
            elif d.get("wheel"):
                name = f"{maker + ' trainer' if maker else 'Trainer'} power {d['number']} (not a power meter)"
            else:
                name = f"{maker} power meter {d['number']}" if maker else f"ANT+ power meter {d['number']}"
            out.append({"address": d["address"], "name": name, "rssi": None, "transport": "ant",
                        "maker": maker, "trainer_broadcast": bool(d.get("wheel"))})
        self._save()
        return out

    def connect(self, kind: str, address: str, name: str | None = None) -> None:
        """Remember and connect. Returns once the first attempt finishes (reconnects continue in background)."""
        address = str(address)
        is_ant = address.startswith("ant:")
        if is_ant:
            if kind not in ("hr", "power"):
                raise RuntimeError("ANT+ works for heart rate straps and power meters")
            cid = antp.parse_address(address)
            if not cid or cid[0] != antp.DEVICE_TYPES[kind]:
                raise RuntimeError(f"not an ANT+ {kind} address: {address}")
            if not self.ant_enabled:
                raise RuntimeError("ANT+ is disabled (JUSTWATTS_ANT=off)")
        if kind == "trainer" and self.mode == "sim":
            self.set_sim(False)
        if self._wanted[kind]:
            self._drop_link(kind)  # a new device for this kind replaces the old one (maybe on the other radio)
        own = name or address
        info = {"address": address, "name": self.names.get(address) or own, "device_name": own}
        if is_ant:
            info["transport"] = "ant"
        setattr(self, kind, info)
        self._wanted[kind] = True
        self._dormant.pop(kind, None)
        self._save()
        self._set_state(kind, "connecting")
        self.error = None
        if is_ant:
            self._ant_want(kind)
        else:
            self._spawn(kind)

    def rename(self, kind: str, name: str) -> dict:
        """The rider's own name for the connected device of this kind; empty puts its own name back."""
        info = getattr(self, kind, None)
        if not info or not self._wanted.get(kind):
            raise RuntimeError(f"no {kind} connected")
        name = " ".join(str(name or "").split())[:40]
        addr = info["address"]
        info.setdefault("device_name", info.get("name") or addr)
        if name and name != info["device_name"]:
            self.names[addr] = name
            info["name"] = name
        else:
            self.names.pop(addr, None)
            info["name"] = info["device_name"]
        self._save()
        return {"name": info["name"], "device_name": info["device_name"]}

    def disconnect(self, kind: str) -> None:
        self._wanted[kind] = False
        self._dormant.pop(kind, None)
        self._save()
        self._drop_link(kind)
        if kind == "trainer":
            self._tclient = None
            if self.mode != "sim":
                self.mode = "none"
            self.r.power = self.r.cadence = self.r.speed = 0
            if self.r.hr_src == "hub":
                self.r.hr_src = None
        elif kind == "shifter":
            self._sclient = None
            self.shifter_state = None
            self._held = 0
        elif kind == "power":
            self._pclient = None
            self.power_state = None
            self.calibration = None
        elif kind == "fan":
            self._fclient = None
            self.fan_state = None
            self.fan_info, self._fan_sent = {}, None
        else:
            self._hclient = None
            self.hr_connected = False
            self.hr_state = None
            if self.r.hr_src not in ("hub", "sim"):
                self.r.hr_src = None
        if kind in self.src:
            self.src[kind] = {"v": {}, "t": {}}
        if kind in ("power", "hr", "trainer"):
            self._merge()

    # ---------- battery ----------
    BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"
    LOW_PCT = 20  # Bluetooth percent at or under this reads as low; 10 as critical

    async def _ble_battery(self, kind: str, c) -> None:
        """Battery Service level (percent): read once, then follow notifications where the device sends them."""
        chars = {str(ch.uuid).lower() for sv in (getattr(c, "services", None) or [])
                 for ch in (getattr(sv, "characteristics", None) or [])}
        if self.BATTERY_LEVEL not in chars or not hasattr(c, "read_gatt_char"):
            return

        def take(data):
            d = bytes(data)
            if d and d[0] <= 100:
                pct = d[0]
                st = "critical" if pct <= 10 else "low" if pct <= self.LOW_PCT else "ok" if pct <= 50 else "good"
                self._set_battery(kind, {"status": st, "volts": None, "pct": pct})
        try:
            take(await asyncio.wait_for(c.read_gatt_char(self.BATTERY_LEVEL), 5))
            await c.start_notify(self.BATTERY_LEVEL, lambda _s, d: take(d))
        except Exception:  # noqa: BLE001 - a battery we can't read is no reason to drop the device
            pass

    def _set_battery(self, kind: str, b: dict) -> None:
        old = self.battery.get(kind) or {}
        self.battery[kind] = {**b, "at": time.time()}
        if b.get("status") in ("low", "critical") and old.get("status") != b["status"]:
            name = (getattr(self, kind) or {}).get("name") or kind
            self.log(f"{name}: battery {b['status']}" + (f" ({b['pct']} %)" if b.get("pct") is not None else ""))

    def _drop_link(self, kind: str) -> None:
        """Stop the current link for this kind, on whichever radio it runs."""
        self.battery.pop(kind, None)
        if self._radio and kind in ("hr", "power"):
            self._radio.set(kind, None)
            self._decoders.pop(kind, None)
        task = self._tasks.pop(kind, None)
        client = self._client(kind)

        async def go():
            if task:
                task.cancel()
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
        if self._loop and (task or client is not None):
            try:
                self._run(go(), 10)
            except Exception:  # noqa: BLE001
                pass
        self._set_client(kind, None)

    def calibrate(self) -> dict:
        """Ask the power meter for a zero offset (ANT+ only). The answer shows in status()['calibration']."""
        if not self._wanted["power"] or not self._is_ant(self.power):
            raise RuntimeError("Calibration works with an ANT+ power meter")
        if self.power_state != "connected":
            raise RuntimeError("The power meter is not connected yet")
        self.calibration = {"state": "pending", "at": time.time()}
        self._ant().send_ack("power", antp.calibration_request())
        return self.calibration

    SPIN_UNSUPPORTED = {
        "wahoo": "Spin-down on a KICKR without FTMS isn't supported here yet: Wahoo's own protocol for it isn't "
                 "public. Use the Wahoo app or an ELEMNT/BOLT/ROAM for now.",
        "cps": "This trainer has no control, so it can't be asked for a spin-down.",
    }

    def start_spindown(self) -> dict:
        """Ask the trainer for a spin-down calibration (FTMS or Tacx FE-C). Progress shows in status()['spindown']."""
        if self.mode != "ble" or not self.trainer:
            raise RuntimeError("Connect the trainer first")
        why = self.SPIN_UNSUPPORTED.get(self.tproto or "")
        if why:
            raise RuntimeError(why)
        self.spindown = {"state": "starting", "at": time.time()}
        self.log(f"spin-down requested ({self.tproto})")

        async def go():
            if self.tproto == "fec":
                c = self._tclient
                await asyncio.wait_for(c.write_gatt_char(ftms.TACX_RX, ftms.fec_spin_down(), response=False), 5)
                if self.spindown and self.spindown["state"] == "starting":
                    self._spin_update({"state": "speed_up"})
            elif not await self._cp(ftms.cp_spin_down()):
                self._spin_update({"state": "failed", "why": "the trainer didn't accept the request"})
            elif self.spindown and self.spindown["state"] == "starting":
                self._spin_update({"state": "speed_up"})
        try:
            self._run(go(), 10)
        except Exception as e:  # noqa: BLE001
            self._spin_update({"state": "failed", "why": str(e)})
        return self.spindown

    SPIN_TIMEOUT_S = 120

    def spinning(self) -> bool:
        sd = self.spindown
        if not sd or sd.get("state") not in ("starting", "speed_up", "coast"):
            return False
        if time.time() - sd.get("at", 0) > self.SPIN_TIMEOUT_S:
            self._spin_update({"state": "failed", "why": "no answer from the trainer"})
            return False
        return True

    def _spin_update(self, d: dict) -> None:
        if not d or not self.spindown:
            return
        before = self.spindown.get("state")
        self.spindown = {**self.spindown, **d, "at": time.time()}
        if d.get("state") in ("done", "failed") and before != d["state"]:
            self.log(f"spin-down {d['state']}" + (f" ({d['time_ms']} ms)" if d.get("time_ms") else "") +
                     (f": {d['why']}" if d.get("why") else ""))
            self._sent = None  # the trainer left its mode for the spin-down: send the target again
            if self._loop and self.mode == "ble":
                self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._pump()))

    @staticmethod
    def _is_ant(info: dict | None) -> bool:
        return bool(info) and (info.get("transport") == "ant" or str(info.get("address", "")).startswith("ant:"))

    def _transport(self, info: dict | None) -> str:
        return "ant" if self._is_ant(info) else "ble"

    def _set_state(self, kind: str, state: str | None) -> None:
        if kind == "trainer":
            if self.mode != "sim":
                self.mode = "wait" if state == "connecting" else self.mode
        elif kind == "hr":
            self.hr_state = state
            self.hr_connected = state == "connected"
        elif kind == "power":
            self.power_state = state
        elif kind == "fan":
            self.fan_state = state
        else:
            self.shifter_state = state

    def set_sim(self, on: bool, w=...) -> None:
        r = self.r
        if w is not ...:
            self.sim_w = None if w is None else max(0, min(1500, round(float(w))))
        if on:
            if self.mode in ("ble", "wait"):
                self.disconnect("trainer")
            self.mode = "sim"
            r.hr_src = "sim"
        elif self.mode == "sim":
            self.mode = "none"
            r.power = r.cadence = r.speed = 0
            if r.hr_src == "sim":
                r.hr_src = None
                r.hr = 0

    def want(self, cmd: dict) -> None:
        """Latest wanted trainer command ({'k': 'erg', 'w': W} or {'k': 'sim', 'g': grade}); coalesced."""
        self._want = cmd
        if self._loop and self.mode == "ble":
            self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._pump()))

    @property
    def wanted_cmd(self) -> dict | None:
        return self._want

    def set_gear(self, gear: int) -> None:
        gear = max(1, min(ftms.GEARS, int(gear)))
        if gear != self.gear:
            self.gear = gear
            if self._loop and self.mode == "ble":
                self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._pump()))

    def shift(self, steps: int) -> None:
        """Shifter presses (+ harder, - easier). Riding by grade they move the virtual gear at once;
        in ERG or level mode the engine turns them into its +/- (it reads shift_net every tick)."""
        if not steps:
            return
        if (self._want or {"k": "sim"})["k"] == "sim":
            gear = max(1, min(ftms.GEARS, self.gear + steps))
            if gear != self.gear:
                self.gear = gear
                if self._loop and self.mode == "ble":
                    self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._pump()))
        else:
            self.shift_net += steps

    def _client(self, kind: str):
        return {"trainer": self._tclient, "hr": self._hclient, "shifter": self._sclient, "power": self._pclient,
                "fan": self._fclient}[kind]

    def _set_client(self, kind: str, c) -> None:
        setattr(self, {"trainer": "_tclient", "hr": "_hclient", "shifter": "_sclient", "power": "_pclient",
                       "fan": "_fclient"}[kind], c)

    # ---------- BLE internals (run on the BLE loop) ----------
    def _spawn(self, kind: str) -> None:
        if not self._loop:
            return

        def mk():
            old = self._tasks.get(kind)
            if old and not old.done():
                return
            self._tasks[kind] = asyncio.ensure_future(self._keep(kind))
        self._loop.call_soon_threadsafe(mk)

    async def _keep(self, kind: str) -> None:
        """Connect, then reconnect after every drop until the user disconnects."""
        tries = 0
        wake = self._drop_events.setdefault(kind, asyncio.Event())
        while self._wanted[kind]:
            client = self._client(kind)
            if client is not None and client.is_connected:
                try:  # a disconnect callback wakes us at once; the timeout also catches silent drops
                    await asyncio.wait_for(wake.wait(), 1.0)
                except asyncio.TimeoutError:
                    pass
                wake.clear()
                continue
            try:
                await {"trainer": self._connect_trainer, "hr": self._connect_hr, "shifter": self._connect_shifter,
                       "power": self._connect_power, "fan": self._connect_fan}[kind]()
                tries = 0
                self.error = None
            except asyncio.CancelledError:
                raise
            except HRNotReady:
                self.error = None
                await asyncio.sleep(3 * self.backoff)  # rediscover services every few seconds
            except ShifterLocked:
                await self._teardown(kind)
                self.error = SHIFTER_LOCKED
                self.shifter_state = "locked"
                await asyncio.sleep(10 * self.backoff)  # try again: the rider may unlock it in Zwift meanwhile
            except Exception as e:  # noqa: BLE001 - keep trying, report the reason
                tries += 1
                self.error = f"{kind}: {e}"[:200]
                await self._teardown(kind)  # never keep a half set-up client around
                if kind == "trainer" and self.mode != "sim":
                    self.mode = "wait"
                if kind == "hr":
                    self.hr_state = "connecting"
                if kind == "shifter":
                    self.shifter_state = "connecting"
                if kind == "power":
                    self.power_state = "connecting"
                if kind == "fan":
                    self.fan_state = "connecting"
                delay = min(10.0, 0.5 * 2 ** min(tries, 5)) * (0.75 + 0.5 * random.random())
                await asyncio.sleep(delay * self.backoff)

    async def _teardown(self, kind: str) -> None:
        c = self._client(kind)
        self._set_client(kind, None)
        if c is not None:
            try:
                await c.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def _lost(self, kind: str):
        def cb(client):
            current = self._client(kind)
            if current is not None and client is not current:
                self.stats["stale_events"] += 1
                return  # an old client reporting late; the current link is fine
            self.stats["drops"] += 1
            self.log(f"{kind} disconnected")
            ev = self._drop_events.get(kind)
            if ev is not None:
                ev.set()
            if kind == "trainer":
                self._sent = None
                if self.mode == "ble":
                    self.mode = "wait" if self._wanted["trainer"] else "none"
            elif kind == "shifter":
                self._held = 0
                if self._wanted["shifter"]:
                    self.shifter_state = "connecting"
            elif kind == "power":
                if self._wanted["power"]:
                    self.power_state = "connecting"
            elif kind == "fan":
                self._fan_sent = None
                if self._wanted["fan"]:
                    self.fan_state = "connecting"
            else:
                self.hr_connected = False
                if self._wanted["hr"]:
                    self.hr_state = "connecting"
        return cb

    def _new_client(self, ble: Any, kind: str, address: str, fresh: bool = False) -> Any:
        """A Bluetooth client whose notifications and writes go to the device debug log while it is on.
        fresh: on Windows, read the device's services from the device, not Windows' cache (a stale cache can
        lack a characteristic: seen with a KICKR Headwind, every write 'not found')."""
        try:
            extra = {"winrt": {"use_cached_services": False}} if fresh and sys.platform == "win32" else {}
            c = ble.BleakClient(address, disconnected_callback=self._lost(kind), timeout=15, **extra)
        except TypeError:  # a Bluetooth library (or stand-in) without that option
            c = ble.BleakClient(address, disconnected_callback=self._lost(kind), timeout=15)
        dev = f"{kind}:{address}"
        notify, write = c.start_notify, c.write_gatt_char

        def short(char: Any) -> str:
            u = str(getattr(char, "uuid", char)).lower()
            return u[4:8] if u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb") else u[:8]

        async def start_notify(char, cb, *a, **kw):
            ch = short(char)

            def logged(sender, data):
                tr = self.trace
                if tr is not None:
                    tr.write("IN", dev, ch, data)
                return cb(sender, data)
            return await notify(char, logged, *a, **kw)

        async def write_gatt_char(char, data, *a, **kw):
            tr = self.trace
            if tr is not None:
                tr.write("OUT", dev, short(char), data)
            return await write(char, data, *a, **kw)
        c.start_notify, c.write_gatt_char = start_notify, write_gatt_char
        return c

    async def _connect_trainer(self) -> None:
        ble = self.ble_module()
        await self._teardown("trainer")
        c = self._new_client(ble, "trainer", self.trainer["address"])
        self._tclient = c
        await c.connect()
        proto = self._trainer_protocol(c)
        await self._ble_battery("trainer", c)
        if proto != "ftms":
            return await self._connect_legacy(c, proto)
        self.tproto = "ftms"

        def on_data(_s, data):
            if c is not self._tclient:
                return  # notification from a client we already replaced
            try:
                d = ftms.parse_indoor_bike_data(data)
            except Exception:  # noqa: BLE001 - malformed packet
                return
            vals = {"speed": d.get("speed_kmh"), "cadence": d.get("cadence"), "power": d.get("power"), "hr": d.get("hr") or None}
            self._update("trainer", {k: v for k, v in vals.items() if v is not None})

        def on_cp(_s, data):
            if c is not self._tclient or not self._loop:
                return
            v = bytes(data)
            self._loop.call_soon_threadsafe(self._on_cp_response, v)

        await c.start_notify(ftms.INDOOR_BIKE_DATA, on_data)
        await c.start_notify(ftms.CONTROL_POINT, on_cp)
        try:  # spin-down progress (and other machine status); optional
            await c.start_notify(ftms.FM_STATUS, lambda _s, d: c is self._tclient and self._spin_update(ftms.parse_fm_status(bytes(d))))
        except Exception:  # noqa: BLE001
            pass
        if not await self._cp(ftms.cp_request_control()):
            raise RuntimeError("trainer refused control")
        await self._cp(ftms.cp_start())
        self._sent = None  # re-apply the current target on every (re)connect
        if self.mode != "sim":
            self.mode = "ble"
        self.stats["connects"] += 1
        self.log(f"trainer connected: {self.trainer.get('name')}")
        await self._pump()

    @staticmethod
    def _trainer_protocol(c) -> str:
        """FTMS when the trainer has it (or when the services are unknown); else Wahoo's own control in the
        Cycling Power service (KICKR before FTMS); else Cycling Power alone: power and cadence, no control."""
        svcs = getattr(c, "services", None)
        if not svcs:
            return "ftms"
        uuids, chars = set(), set()
        for sv in svcs:
            uuids.add(str(sv.uuid).lower())
            chars.update(str(ch.uuid).lower() for ch in getattr(sv, "characteristics", []) or [])
        if not uuids:
            return "ftms"
        if ftms.FTMS_SERVICE in uuids:
            return "ftms"
        if ftms.TACX_SERVICE in uuids:
            return "fec"
        if ftms.WAHOO_TRAINER in chars:
            return "wahoo"
        if ftms.CPS_SERVICE in uuids:
            return "cps"
        raise RuntimeError("no trainer service (FTMS, Tacx FE-C, Wahoo or Cycling Power) on this device")

    async def _connect_legacy(self, c, proto: str) -> None:
        """A trainer without FTMS: data from Cycling Power; control (Wahoo) through Wahoo's characteristic."""
        self.tproto = proto
        self._tcrank, self._twheel = ftms.CrankCadence(), ftms.WheelSpeed()

        def on_cps(_s, data):
            if c is not self._tclient:
                return
            try:
                d = ftms.parse_cycling_power(data)
            except Exception:  # noqa: BLE001
                return
            now = self.clock()
            vals = {"power": d["power"]}
            if "crank" in d:
                rpm = self._tcrank.feed(*d["crank"], now)
                if rpm is not None:
                    vals["cadence"] = rpm
                elif self._tcrank.prev is not None and "cadence" in self.src["trainer"]["v"]:
                    vals["cadence"] = self._tcrank.rpm
            if "wheel" in d:
                kmh = self._twheel.feed(*d["wheel"], now)
                vals["speed"] = self._twheel.kmh if kmh is None else kmh
            self._update("trainer", vals)

        if proto == "fec":
            parser = antp.Parser()

            def on_fec(_s, data):
                if c is not self._tclient:
                    return
                for mid, p in parser.feed(bytes(data)):
                    if mid in (antp.MSG_BROADCAST, antp.MSG_ACKNOWLEDGED) and len(p) >= 9:
                        pg = bytes(p[1:9])
                        if self.spindown and pg[0] in (0x01, 0x02):
                            self._spin_update(ftms.parse_fec_calibration(pg))
                        d = ftms.parse_fec_page(pg)
                        vals = {"power": d.get("power"), "cadence": d.get("cadence"), "speed": d.get("speed_kmh"), "hr": d.get("hr")}
                        vals = {k: v for k, v in vals.items() if v is not None}
                        if vals:
                            self._update("trainer", vals)
            await c.start_notify(ftms.TACX_TX, on_fec)
            self._fec_wind = None
        else:
            await c.start_notify(ftms.CPS_MEASUREMENT, on_cps)
        if proto == "wahoo":
            def on_answer(_s, data):  # command answers come as indications: 01 <opcode> = done
                d = bytes(data)
                self.stats["wahoo_answers"] = self.stats.get("wahoo_answers", 0) + 1
                if d[:1] != b"\x01":
                    self.log(f"KICKR answered {d.hex()} (not done)")
                w = self._wahoo_wait
                if w and len(d) >= 2 and d[1] == w[0] and not w[1].done():
                    w[1].set_result(d[0] == 1)
            await c.start_notify(ftms.WAHOO_TRAINER, on_answer)
            try:  # some firmware wants the unlock; the rest ignore or refuse it
                await asyncio.wait_for(c.write_gatt_char(ftms.WAHOO_TRAINER, ftms.WAHOO_UNLOCK, response=True), 5)
            except Exception:  # noqa: BLE001
                pass
            self._wahoo_rider = None
            for f in (ftms.wahoo_wheel(), ftms.wahoo_wind(0)):
                await self._wahoo_write(f)
        self._sent = None
        if self.mode != "sim":
            self.mode = "ble"
        self.stats["connects"] += 1
        how = {"wahoo": "Wahoo control", "fec": "Tacx FE-C"}.get(proto, "power only, no control")
        self.log(f"trainer connected: {self.trainer.get('name')} ({how})")
        await self._pump()

    def _mass(self) -> float:
        """Rider plus bike, for a Wahoo trainer's simulation (FTMS trainers use their own)."""
        try:
            w = float((self.settings() or {}).get("weight") or 0)
        except (TypeError, ValueError):
            w = 0.0
        return (w if 30 <= w <= 200 else 75.0) + 9.0

    async def _wahoo_write(self, data: bytes, retries: int = 3) -> bool:
        """Write one Wahoo command with response; retry a failed write (KICKRs drop some)."""
        for attempt in range(retries):
            c = self._tclient
            if c is None or not c.is_connected:
                return False
            self.stats["cp_writes"] += 1
            if attempt:
                self.stats["cp_retries"] += 1
            try:
                await asyncio.wait_for(c.write_gatt_char(ftms.WAHOO_TRAINER, data, response=True), 5)
                return True
            except Exception as e:  # noqa: BLE001
                again = attempt + 1 < retries
                self.log(f"Wahoo write {data.hex()} failed: {e}" + (" (trying again)" if again else ""))
                await asyncio.sleep(0.3 * (attempt + 1) * self.backoff)
        self.stats["cp_failures"] += 1
        return False

    async def _send_trainer(self, want: dict) -> bool:
        if self.tproto == "cps":
            return True  # no control on this trainer: nothing to send
        if self.tproto == "fec":
            for f in ftms.fec_commands(want, self.gear, self._fec_wind):
                c = self._tclient
                if c is None or not c.is_connected:
                    return False
                try:
                    self.stats["cp_writes"] += 1
                    await asyncio.wait_for(c.write_gatt_char(ftms.TACX_RX, f, response=False), 5)
                except Exception as e:  # noqa: BLE001
                    self.log(f"Tacx write failed: {e}")
                    return False
                if f[4] == 0x32:
                    self._fec_wind = f
            return True
        if self.tproto == "wahoo":
            for f in ftms.wahoo_commands(want, self.gear, self._mass(), self._wahoo_rider):
                # the simulation setup switches the KICKR's mode: a grade sent before it answers is refused as busy
                # (GATT error 0x80, seen on a 2015 KICKR), so wait for its answer, briefly, before the next frame
                settle = f[0] == 0x43
                if settle:
                    self._wahoo_wait = (0x43, asyncio.get_running_loop().create_future())
                try:
                    if not await self._wahoo_write(f):
                        return False
                    if settle:
                        try:
                            await asyncio.wait_for(asyncio.shield(self._wahoo_wait[1]), 1.0 * self.backoff)
                        except asyncio.TimeoutError:
                            pass  # no answer: firmware that doesn't indicate; carry on
                finally:
                    if settle:
                        self._wahoo_wait = None
                if settle:
                    self._wahoo_rider = f
            if want.get("k") != "sim":
                self._wahoo_rider = None  # back to grade later: the setup goes again (it starts simulation mode)
            return True
        return await self._cp(ftms.cp_command(want, self.gear))

    def _on_cp_response(self, v: bytes) -> None:
        """Response indication: 0x80, request opcode, result (0x01 success)."""
        if len(v) < 3 or v[0] != ftms.OP_RESPONSE:
            return
        if v[1] == ftms.OP_SPIN_DOWN and self.spindown:
            self._spin_update(ftms.parse_spin_response(v) if v[2] == 0x01 else {"state": "failed", "why": f"result {v[2]}"})
        pend = self._cp_pending
        if pend and pend[0] == v[1]:
            pend[2][0] = v[2]
            pend[1].set()
        elif v[2] == ftms.RESULT_CONTROL_NOT_PERMITTED:  # unsolicited: the trainer dropped our control
            self._sent = None
            asyncio.ensure_future(self._recontrol())

    async def _cp(self, data: bytes, retries: int = 3) -> bool:
        """Write a control point command and check the trainer's response; retry on failure.
        A write the trainer acknowledged but never answered counts as done (some trainers skip
        indications); explicit failures and write errors are retried with a short backoff."""
        for attempt in range(retries):
            c = self._tclient
            if c is None or not c.is_connected:
                return False
            ev, box = asyncio.Event(), [None]
            self._cp_pending = (data[0], ev, box)
            self.stats["cp_writes"] += 1
            if attempt:
                self.stats["cp_retries"] += 1
            try:
                await asyncio.wait_for(c.write_gatt_char(ftms.CONTROL_POINT, data, response=True), 5)
            except Exception as e:  # noqa: BLE001
                self.log(f"control point write failed: {e}")
                await asyncio.sleep(0.2 * (attempt + 1) * self.backoff)
                continue
            try:
                await asyncio.wait_for(ev.wait(), self.cp_timeout)
            except asyncio.TimeoutError:
                self.stats["cp_no_indication"] += 1
                return True
            finally:
                self._cp_pending = None
            res = box[0]
            if res == 0x01:
                return True
            if res in (0x02, 0x03):  # op code not supported / invalid parameter: retrying will not help
                self.stats["cp_rejected"] += 1
                self.log(f"trainer rejected {data.hex()} (result {res})")
                return True
            if res == ftms.RESULT_CONTROL_NOT_PERMITTED and data[0] != ftms.OP_REQUEST_CONTROL:
                await self._cp(ftms.cp_request_control(), retries=1)
            await asyncio.sleep(0.2 * (attempt + 1) * self.backoff)
        self.stats["cp_failures"] += 1
        return False

    async def _connect_hr(self) -> None:
        ble = self.ble_module()
        await self._teardown("hr")
        c = self._new_client(ble, "hr", self.hr["address"])
        self._hclient = c
        await c.connect()
        name = self.hr.get("name") or "strap"

        def on_hr(_s, data):
            if c is not self._hclient:
                return
            try:
                hr = ftms.parse_hr_measurement(data)
            except Exception:  # noqa: BLE001
                return
            self._update("hr", {"hr": hr} if hr else {})

        self.hr_state = "connecting"
        try:
            await c.start_notify(ftms.HR_MEASUREMENT, on_hr)
        except Exception as e:  # noqa: BLE001
            # Some straps (seen on a Wahoo TRACKR) only expose the HR service once they detect a
            # heartbeat. Drop the link and rediscover in a few seconds instead of failing.
            self.hr_state = "waiting_heartbeat"
            try:
                await c.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._hclient = None
            raise HRNotReady(f"strap found, waiting for heartbeat ({e})") from None
        self.hr_connected = True
        self.hr_state = "connected"
        await self._ble_battery("hr", c)
        if self.mode != "sim":
            self.r.hr_src = name
        self.log(f"HR connected: {name}")

    async def _connect_shifter(self) -> None:
        """Zwift Ride: subscribe, then write "RideOn"; button reports arrive as notifications."""
        ble = self.ble_module()
        await self._teardown("shifter")
        c = self._new_client(ble, "shifter", self.shifter["address"])
        self._sclient = c
        await c.connect()
        uuids = {str(s.uuid).lower() for s in (getattr(c, "services", None) or [])}
        if uuids and not uuids & {ftms.ZWIFT_RIDE_SERVICE, ftms.ZWIFT_SERVICE_OLD}:
            raise ShifterLocked()
        self._held = 0

        def on_buttons(_s, data):
            if c is not self._sclient:
                return
            held = ftms.parse_ride_buttons(data)
            if held is None:
                return
            steps = ftms.ride_shift(held, self._held)
            self._held = held
            self.shift(steps)

        await c.start_notify(ftms.ZWIFT_ASYNC, on_buttons)
        await c.start_notify(ftms.ZWIFT_SYNC_TX, lambda _s, _d: None)  # the "RideOn" answer
        await c.write_gatt_char(ftms.ZWIFT_SYNC_RX, ftms.RIDE_ON, response=False)
        self.shifter_state = "connected"
        self.log(f"shifters connected: {self.shifter.get('name')}")

    async def _connect_fan(self) -> None:
        """Wahoo KICKR Headwind: manual mode (the app sets the speed), and its state reports."""
        ble = self.ble_module()
        await self._teardown("fan")
        c = self._new_client(ble, "fan", self.fan["address"], fresh=True)
        self._fclient = c
        await c.connect()
        if not _has_char(c, ftms.HEADWIND_CTRL):
            await c.disconnect()  # services not read yet or stale: the reconnect reads them again
            raise RuntimeError("the fan's control characteristic is missing; reconnecting")

        def on_state(_s, data):
            if c is self._fclient:
                d = ftms.parse_headwind(bytes(data))
                if d:
                    self.fan_info = d
        try:
            await c.start_notify(ftms.HEADWIND_CTRL, on_state)
        except Exception:  # noqa: BLE001 - control works without the reports
            pass
        self._fan_sent = None
        self.fan_state = "connected"
        self.log(f"fan connected: {self.fan.get('name')}")
        await self._fan_pump()

    def fan_set(self, pct: float | None) -> None:
        """Wanted fan speed in % (0 = off); None leaves the fan as it is."""
        self._fan_want = None if pct is None else max(0, min(100, int(round(pct))))
        if self._loop and self._wanted["fan"]:
            self._loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._fan_pump()))

    async def _fan_pump(self) -> None:
        c, want = self._fclient, self._fan_want
        if c is None or not c.is_connected or want is None or want == self._fan_sent:
            return
        try:
            if want == 0:
                frames = [ftms.HEADWIND_OFF]
            else:  # manual mode first (after a connect, or coming from off), then the speed
                frames = ([ftms.HEADWIND_MANUAL] if not self._fan_sent else []) + [ftms.headwind_speed(want)]
            for f in frames:  # the characteristic is write-without-response
                await asyncio.wait_for(c.write_gatt_char(ftms.HEADWIND_CTRL, f, response=False), 5)
            self._fan_sent = want
            self._fan_err = None
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if msg != getattr(self, "_fan_err", None):  # once per different failure, not at every speed change
                self._fan_err = msg
                self.log(f"fan write failed: {msg}")
            if "not found" in msg.lower():
                try:
                    await c.disconnect()  # stale services: reconnect and read them again
                except Exception:  # noqa: BLE001
                    pass

    async def _connect_power(self) -> None:
        """Bluetooth power meter (Cycling Power service): power, and cadence from the crank revolutions."""
        ble = self.ble_module()
        await self._teardown("power")
        c = self._new_client(ble, "power", self.power["address"])
        self._pclient = c
        await c.connect()
        self._crank = ftms.CrankCadence()

        def on_power(_s, data):
            if c is not self._pclient:
                return
            try:
                d = ftms.parse_cycling_power(data)
            except Exception:  # noqa: BLE001
                return
            vals = {"power": d["power"]}
            if "crank" in d:
                rpm = self._crank.feed(*d["crank"], self.clock())
                if rpm is not None:
                    vals["cadence"] = rpm
                elif self._crank.prev is not None and "cadence" in self.src["power"]["v"]:
                    vals["cadence"] = self._crank.rpm  # no new crank event in this notification: same cadence
            self._update("power", vals)

        await c.start_notify(ftms.CPS_MEASUREMENT, on_power)
        self.power_state = "connected"
        await self._ble_battery("power", c)
        self.log(f"power meter connected: {self.power.get('name')}")

    # ---------- ANT+ ----------
    def _ant(self) -> AntRadio:
        if not self.ant_enabled:
            raise RuntimeError("ANT+ is disabled (JUSTWATTS_ANT=off)")
        if self._radio is None:
            def trace(d: str, b: bytes) -> None:
                tr = self.trace
                if tr is not None:
                    tr.write(d, "ant", "stick", b)
            self._radio = AntRadio(self._on_ant, self._on_ant_state, transport=self._ant_transport, log=self.log,
                                   clock=self.clock, backoff=self.backoff, trace=trace)
        return self._radio

    def _ant_want(self, kind: str) -> None:
        info = getattr(self, kind) or {}
        cid = antp.parse_address(info.get("address", ""))
        if not cid:
            self.error = f"{kind}: bad ANT+ address {info.get('address')}"
            return
        dev_type, num, trans = cid
        self._decoders[kind] = antp.decoder(dev_type)
        self._ant().set(kind, (dev_type, num, trans))

    def _on_ant(self, kind: str, page: bytes, now: float) -> None:
        dec = self._decoders.get(kind)
        if dec is None or not self._wanted.get(kind):
            return
        info = getattr(self, kind) or {}
        common = antp.common_page(antp.DEVICE_TYPES[kind], page)
        if "maker" in common and self.makers.get(info.get("address")) != common["maker"] and info.get("address"):
            self.makers[info["address"]] = common["maker"]
            maker = antp.maker_name(common["maker"])
            for generic, named in ((f"ANT+ power meter ", f"{maker} power meter "), (f"ANT+ heart rate ", f"{maker} heart rate ")):
                # the maker's page comes about every 30 s, often after connecting: name the device now
                if maker and str(info.get("device_name", "")).startswith(generic):
                    info["device_name"] = named + info["device_name"][len(generic):]
                    if info.get("address") not in self.names:
                        info["name"] = info["device_name"]
            self._save()
        if "battery" in common:
            self._set_battery(kind, common["battery"])
        vals = dec.feed(page, now)
        cal = vals.pop("calibration", None)
        if cal is not None:
            self.calibration = {"state": "done" if cal["ok"] else "failed", "offset": cal["offset"], "at": time.time()}
            self.log(f"power meter calibration {'ok' if cal['ok'] else 'failed'}, offset {cal['offset']}")
        self._update(kind, vals)

    def _on_ant_state(self, kind: str, state: str) -> None:
        if kind == "stick":
            if state in ("missing", "access", "nobackend", "nolib") and state != getattr(self, "_stick_said", None):
                self.log(f"ANT+ stick: {state}")  # once per change, not at every retry
            if state != "opening":  # every retry passes through opening: not a change worth a new line
                self._stick_said = state
            return
        if kind not in ("hr", "power") or not self._wanted.get(kind) or not self._is_ant(getattr(self, kind)):
            return
        self._set_state(kind, state)
        if kind == "hr" and state == "connected" and self.mode != "sim":
            self.r.hr_src = (self.hr or {}).get("name") or "strap"
        if state == "connected":
            self.log(f"{kind} connected over ANT+: {(getattr(self, kind) or {}).get('name')}")

    # ---------- sources ----------
    def _update(self, sid: str, vals: dict) -> None:
        """New values from one source; then re-pick every reading."""
        now = self.clock()
        st = self.src[sid]
        for k, v in vals.items():
            st["v"][k] = v
            st["t"][k] = now
        self._merge(now)

    def refresh(self) -> None:
        """Re-pick the readings so a source that went quiet hands over (the engine calls this every tick).
        Only needed with a power meter or strap: alone, the trainer's own data drives the readings."""
        if self._wanted["power"] or self._wanted["hr"]:
            self._merge()

    def _merge(self, now: float | None = None) -> None:
        if self.mode == "sim":
            return  # the engine's simulated rider writes the readings itself
        now = self.clock() if now is None else now
        picks = self.picks()
        r = self.r
        latest = None
        for f, (order, win) in FIELDS.items():
            pick = picks[f]
            cand = (pick,) + tuple(s for s in order if s != pick) if pick != "auto" else order
            chosen = None
            for sid in cand:
                t = self.src[sid]["t"].get(f)
                if t is not None and now - t < win:
                    chosen = sid
                    break
            self.used[f] = chosen
            if f == "hr":
                if chosen:
                    r.hr, r.hr_last = self.src[chosen]["v"]["hr"], self.src[chosen]["t"]["hr"]
                    r.hr_src = "hub" if chosen == "trainer" else (self.hr or {}).get("name") or "strap"
                continue
            if chosen:
                setattr(r, f, self.src[chosen]["v"][f])
                t = self.src[chosen]["t"][f]
                latest = t if latest is None else max(latest, t)
            else:
                setattr(r, f, 0)
        tv = self.src["trainer"]
        if "speed" in tv["t"] and now - tv["t"]["speed"] < 3.0:
            r.speed = tv["v"]["speed"]
            latest = tv["t"]["speed"] if latest is None else max(latest, tv["t"]["speed"])
        else:
            r.speed = 0
        if latest is not None:
            r.last = latest

    async def _recontrol(self) -> None:
        await self._cp(ftms.cp_request_control(), retries=2)
        self._sent = None
        await self._pump()

    async def _pump(self) -> None:
        """Send the latest wanted target (coalesced). Only a confirmed write counts as sent."""
        if self._busy or self.mode != "ble" or not self._want or self.spinning():
            return  # (no targets during a spin-down: any command would end it)
        key = self._key()
        if key == self._sent:
            if self.clock() - self._sent_at < self.reassert_s:
                return
            self.stats["reasserts"] += 1  # same target again: FTMS answers do not echo values, so re-send now and then
        self._busy = True
        ok = False
        try:
            want, key = self._want, self._key()
            ok = await self._send_trainer(want)
            if ok:
                self._sent = key
                self._sent_at = self.clock()
        finally:
            self._busy = False
        if not ok:
            if self.mode == "ble":  # try again shortly; a newer target may replace this one
                self._loop.call_later(1.0 * self.backoff, lambda: asyncio.ensure_future(self._pump()))
            return
        if self._key() != self._sent:
            await self._pump()

    def _key(self) -> str:
        """What is on the trainer: the wanted command, and the gear when it is a grade."""
        w = self._want or {}
        return json.dumps({**w, "gear": self.gear} if w.get("k") == "sim" else w, sort_keys=True)
