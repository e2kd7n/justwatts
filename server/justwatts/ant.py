"""ANT+ codecs: serial message framing and the heart rate and bicycle power data pages.

Pure byte handling, no USB: `antradio.py` drives the stick. Page layouts follow the ANT+ Heart Rate and
Bicycle Power device profiles. A decoder takes one 8-byte page and the time it arrived and returns the
readings it makes fresh ({} when it has nothing new): the hub stamps them with that time.
"""
from __future__ import annotations

import math

SYNC = 0xA4

# message ids
MSG_CHANNEL_EVENT = 0x40   # channel response or event: [ch, msg id (1 = event), code]
MSG_UNASSIGN = 0x41
MSG_ASSIGN = 0x42
MSG_PERIOD = 0x43
MSG_SEARCH_TIMEOUT = 0x44
MSG_RF_FREQ = 0x45
MSG_NETWORK_KEY = 0x46
MSG_RESET = 0x4A
MSG_REQUEST = 0x4D
MSG_OPEN = 0x4B
MSG_CLOSE = 0x4C
MSG_BROADCAST = 0x4E
MSG_ACKNOWLEDGED = 0x4F
MSG_BURST = 0x50
MSG_CHANNEL_ID = 0x51
MSG_ENABLE_EXT = 0x66
MSG_STARTUP = 0x6F

# channel event codes
EV_RX_SEARCH_TIMEOUT = 0x01
EV_RX_FAIL = 0x02
EV_TX_COMPLETED = 0x05
EV_TX_FAILED = 0x06
EV_CHANNEL_CLOSED = 0x07
EV_RX_FAIL_GO_TO_SEARCH = 0x08

# ANT+ device profiles
HR_TYPE, HR_PERIOD = 120, 8070
POWER_TYPE, POWER_PERIOD = 11, 8182
RF_FREQ = 57  # 2457 MHz, every ANT+ profile
DEVICE_TYPES = {"hr": HR_TYPE, "power": POWER_TYPE}
PERIODS = {HR_TYPE: HR_PERIOD, POWER_TYPE: POWER_PERIOD}

# data pages
P_CALIBRATION = 0x01
P_POWER = 0x10
P_WHEEL_TORQUE = 0x11
P_CRANK_TORQUE = 0x12
CAL_REQUEST_MANUAL = 0xAA
CAL_SUCCESS, CAL_FAIL = 0xAC, 0xAF

COAST_S = 2.0      # an event count that stops moving this long means the rider stopped pedalling
HR_STALE_S = 5.0   # no new beat this long: the strap is off the chest (it keeps sending the last value)
PAGE10_PRIORITY_S = 5.0  # after a page 0x10 cadence or power, the torque page only fills gaps for this long


def message(msg_id: int, payload: bytes | list[int]) -> bytes:
    """One serial message: sync, length, id, payload, XOR checksum."""
    body = bytes([SYNC, len(payload), msg_id]) + bytes(payload)
    ck = 0
    for b in body:
        ck ^= b
    return body + bytes([ck])


class Parser:
    """Splits a byte stream into (id, payload) messages; skips noise and bad checksums."""

    def __init__(self):
        self.buf = bytearray()
        self.bad = 0

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self.buf += data
        out = []
        while True:
            i = self.buf.find(SYNC)
            if i < 0:
                self.buf.clear()
                return out
            if i:
                del self.buf[:i]
            if len(self.buf) < 4:
                return out
            n = self.buf[1]
            if len(self.buf) < n + 4:
                return out
            frame = bytes(self.buf[:n + 4])
            ck = 0
            for b in frame[:-1]:
                ck ^= b
            if ck != frame[-1]:
                self.bad += 1
                del self.buf[:1]  # resync on the next sync byte
                continue
            del self.buf[:n + 4]
            out.append((frame[2], frame[3:-1]))


def channel_id(payload: bytes) -> tuple[int, int, int] | None:
    """Device number, device type, transmission type from an extended broadcast (flag 0x80 after the page)."""
    if len(payload) >= 14 and payload[9] & 0x80:
        return payload[10] | payload[11] << 8, payload[12], payload[13]
    return None


def address(dev_type: int, number: int, trans: int) -> str:
    return f"ant:{dev_type}:{number}:{trans}"


def parse_address(addr: str) -> tuple[int, int, int] | None:
    """'ant:11:12345:5' -> (11, 12345, 5); None if it is not an ANT+ address."""
    p = str(addr).split(":")
    if len(p) != 4 or p[0] != "ant":
        return None
    try:
        t, n, tr = int(p[1]), int(p[2]), int(p[3])
    except ValueError:
        return None
    if not (0 <= t <= 255 and 0 < n <= 0xFFFF and 0 <= tr <= 255):
        return None
    return t, n, tr


def calibration_request() -> bytes:
    """Manual zero offset request (Bicycle Power page 0x01)."""
    return bytes([P_CALIBRATION, CAL_REQUEST_MANUAL, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])


class HRDecoder:
    """Heart Rate profile: every page carries beat time (4-5), beat count (6) and computed HR (7)."""

    def __init__(self):
        self.count: int | None = None
        self.t_beat = 0.0

    def feed(self, d: bytes, now: float) -> dict:
        if len(d) < 8:
            return {}
        hr, count = d[7], d[6]
        if count != self.count:
            self.count, self.t_beat = count, now
        elif now - self.t_beat > HR_STALE_S:
            return {}  # same beat for 5 s: the value is the last one the strap saw, not a heartbeat
        return {"hr": hr} if hr else {}


class PowerDecoder:
    """Bicycle Power profile: power-only page 0x10 and crank torque page 0x12 (cadence from crank events,
    for meters that leave the page 0x10 cadence byte invalid). Power is the average over the events since
    the last page, so a missed broadcast does not skew it. Calibration answers come back as 'calibration'."""

    def __init__(self):
        self.p10: tuple[int, int, float] | None = None       # event count, accumulated power, time it last moved
        self.p12: tuple[int, int, int, int, float] | None = None  # events, ticks, period, torque, time it moved
        self.cad10_t = -1e9   # last page 0x10 with a valid cadence
        self.pow10_t = -1e9   # last page 0x10

    def feed(self, d: bytes, now: float) -> dict:
        if len(d) < 8:
            return {}
        page = d[0]
        if page == P_POWER:
            return self._power(d, now)
        if page == P_CRANK_TORQUE:
            return self._crank(d, now)
        if page == P_CALIBRATION and d[1] in (CAL_SUCCESS, CAL_FAIL):
            off = int.from_bytes(d[6:8], "little", signed=True)
            return {"calibration": {"ok": d[1] == CAL_SUCCESS, "offset": off}}
        return {}

    def _power(self, d: bytes, now: float) -> dict:
        ev, cad, acc, inst = d[1], d[3], d[4] | d[5] << 8, d[6] | d[7] << 8
        self.pow10_t = now
        prev = self.p10
        if prev is not None and ev == prev[0]:
            if now - prev[2] > COAST_S:
                out = {"power": 0}
                if now - self.cad10_t < PAGE10_PRIORITY_S or self.p12 is None:
                    out["cadence"] = 0
                return out
            return {}
        if prev is None:
            power = inst
        else:
            dev = (ev - prev[0]) & 0xFF
            power = round(((acc - prev[1]) & 0xFFFF) / dev)
            if power > 3000:  # a rollover we did not see (long gap): trust the instantaneous value
                power = inst
        self.p10 = (ev, acc, now)
        out = {"power": power}
        if cad != 0xFF:
            out["cadence"] = cad
            self.cad10_t = now
        return out

    def _crank(self, d: bytes, now: float) -> dict:
        ev, ticks, cad = d[1], d[2], d[3]
        period, torque = d[4] | d[5] << 8, d[6] | d[7] << 8
        prev = self.p12
        use_cad = now - self.cad10_t >= PAGE10_PRIORITY_S
        use_pow = now - self.pow10_t >= PAGE10_PRIORITY_S
        if prev is not None and ev == prev[0]:
            if now - prev[4] > COAST_S:
                out = {}
                if use_cad:
                    out["cadence"] = 0
                if use_pow:
                    out["power"] = 0
                return out
            return {}
        self.p12 = (ev, ticks, period, torque, now)
        out: dict = {}
        if prev is None:
            if use_cad and cad != 0xFF:
                out["cadence"] = cad
            return out
        dev = (ev - prev[0]) & 0xFF
        dticks = (ticks - prev[1]) & 0xFF
        dperiod = (period - prev[2]) & 0xFFFF
        dtorque = (torque - prev[3]) & 0xFFFF
        if use_cad:
            if cad != 0xFF:
                out["cadence"] = cad
            elif dperiod:
                out["cadence"] = round(60 * dticks * 2048 / dperiod)
        if use_pow and dperiod and dev:
            # average torque (Nm) times average angular velocity (rad/s)
            out["power"] = round(dtorque / (32 * dev) * 2 * math.pi * dticks * 2048 / dperiod)
        return out


def decoder(dev_type: int):
    return HRDecoder() if dev_type == HR_TYPE else PowerDecoder()


# ---------- common pages: who made it, and its battery ----------
# FIT/ANT+ manufacturer ids for makers of power meters, trainers and straps (others show as "maker <id>")
MAKERS = {1: "Garmin", 6: "SRM", 7: "Quarq", 9: "Saris", 15: "Garmin", 23: "Suunto", 29: "power2max",
          32: "Wahoo", 48: "Pioneer", 51: "4iiii", 60: "Rotor", 63: "Specialized", 69: "Stages", 73: "Wattbike",
          86: "Elite", 89: "Tacx", 95: "Stryd", 99: "Look", 107: "Magene", 123: "Polar", 260: "Zwift",
          263: "Favero", 268: "SRAM", 289: "Hammerhead", 294: "COROS"}
BATTERY = {1: "new", 2: "good", 3: "ok", 4: "low", 5: "critical"}  # ANT+ descriptive battery status


def maker_name(mid: int | None) -> str | None:
    return None if mid is None else MAKERS.get(mid, f"maker {mid}")


def common_page(dev_type: int, page: bytes) -> dict:
    """Manufacturer and battery from a data page, if it carries them: {"maker": id} or
    {"battery": {"status", "volts", "pct"}}; {} otherwise. Heart rate straps use their own page numbers
    (the top bit toggles); everything else the common pages 0x50 and 0x52."""
    if len(page) < 8:
        return {}
    if dev_type == HR_TYPE:
        n = page[0] & 0x7F
        if n == 2:  # manufacturer information: id in byte 1
            return {"maker": page[1]}
        if n == 7:  # battery status: level %, fractional + coarse voltage, status bits 4-6
            pct = page[1] if page[1] <= 100 else None
            return {"battery": _battery(page[3], page[2], pct)}
        return {}
    if page[0] == 0x50:  # manufacturer's information: id in bytes 4-5
        return {"maker": page[4] | page[5] << 8}
    if page[0] == 0x52:  # battery status: fractional voltage byte 6, coarse voltage and status byte 7
        return {"battery": _battery(page[7], page[6], None)}
    return {}


def _battery(desc: int, frac: int, pct: int | None) -> dict:
    coarse = desc & 0x0F
    volts = round(coarse + frac / 256, 2) if coarse != 0x0F else None
    return {"status": BATTERY.get(desc >> 4 & 0x07), "volts": volts, "pct": pct}
