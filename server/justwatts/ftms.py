"""Bluetooth FTMS + Heart Rate byte codecs (pure functions, no I/O). Mirrors the original browser code."""
from __future__ import annotations

import struct


def uuid16(x: int) -> str:
    return f"0000{x:04x}-0000-1000-8000-00805f9b34fb"


FTMS_SERVICE = uuid16(0x1826)
INDOOR_BIKE_DATA = uuid16(0x2AD2)
CONTROL_POINT = uuid16(0x2AD9)
HR_SERVICE = uuid16(0x180D)
HR_MEASUREMENT = uuid16(0x2A37)
CPS_SERVICE = uuid16(0x1818)         # Cycling Power: a Bluetooth power meter
CPS_MEASUREMENT = uuid16(0x2A63)

OP_REQUEST_CONTROL = 0x00
OP_START = 0x07
OP_TARGET_RESISTANCE = 0x04
OP_TARGET_POWER = 0x05
OP_SIMULATION = 0x11
OP_RESPONSE = 0x80
RESULT_CONTROL_NOT_PERMITTED = 0x05

# Virtual gears: 24, spaced evenly in ratio from 0.75 to 5.49 (about 9 % a gear); gear 12 is the
# trainer's own feel, so a ride without shifters sends exactly what it always did.
GEARS = 24
NEUTRAL_GEAR = 12
GEAR_STEP = (5.49 / 0.75) ** (1 / (GEARS - 1))
GRADE_MIN, GRADE_MAX = -15.0, 20.0  # course.py G_MIN..G_MAX: a geared grade stays inside it


def gear_factor(gear: int) -> float:
    """How much harder than neutral a gear is (ratio / neutral ratio)."""
    return GEAR_STEP ** (max(1, min(GEARS, int(gear))) - NEUTRAL_GEAR)


# ---------- Zwift Ride shifters ----------
# Reverse engineered by the community (BikeControl app, makinolo.com, others); checked against two
# independent working implementations. Connect to the LEFT controller only: it reports both sides.
ZWIFT_MANUFACTURER_ID = 0x094A
ZWIFT_RIDE_LEFT = 0x08   # first byte of the manufacturer data; 0x07 is the right controller
ZWIFT_RIDE_SERVICE = uuid16(0xFC82)
ZWIFT_SERVICE_OLD = "00000001-19ca-4651-86e5-fa29dcdd09d1"
ZWIFT_ASYNC = "00000002-19ca-4651-86e5-fa29dcdd09d1"     # notify: button reports
ZWIFT_SYNC_RX = "00000003-19ca-4651-86e5-fa29dcdd09d1"   # write without response: "RideOn"
ZWIFT_SYNC_TX = "00000004-19ca-4651-86e5-fa29dcdd09d1"   # indicate: "RideOn" answer
RIDE_ON = b"RideOn"
RIDE_KEYPAD = 0x23       # message id of a button report (protobuf RideKeyPadStatus follows)
# ButtonMap bits (a bit reads 0 while its button is held). Left shifts easier, right harder,
# whichever of the two buttons on that side is pressed.
RIDE_SHIFT_EASIER = 0x0100 | 0x0200   # left shifter up / down
RIDE_SHIFT_HARDER = 0x1000 | 0x2000   # right shifter up / down


def _varint(v: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        if i >= len(v) or shift > 63:
            raise ValueError("truncated varint")
        b = v[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, i


def parse_ride_buttons(data: bytes) -> int | None:
    """A Zwift Ride notification -> mask of the buttons held now, or None if it is not a button report."""
    v = bytes(data)
    if len(v) < 2 or v[0] != RIDE_KEYPAD:
        return None
    i, button_map = 1, None
    try:
        while i < len(v):
            key, i = _varint(v, i)
            field, wt = key >> 3, key & 7
            if wt == 0:
                val, i = _varint(v, i)
                if field == 1:
                    button_map = val & 0xFFFFFFFF
            elif wt == 1:
                i += 8
            elif wt == 2:
                n, i = _varint(v, i)
                i += n
            elif wt == 5:
                i += 4
            else:
                break
    except ValueError:
        return None
    if button_map is None:
        return None
    return ~button_map & 0xFFFFFFFF


def ride_shift(held: int, before: int) -> int:
    """Gear steps from one button report: +1 for each harder button just pressed, -1 for each easier one."""
    down = held & ~before
    return bin(down & RIDE_SHIFT_HARDER).count("1") - bin(down & RIDE_SHIFT_EASIER).count("1")


def parse_indoor_bike_data(data: bytes) -> dict:
    """Indoor Bike Data (0x2AD2) -> {speed_kmh?, cadence?, power?, hr?}."""
    v = bytes(data)
    f = struct.unpack_from("<H", v, 0)[0]
    i = 2
    out: dict = {}
    if not f & 1:  # bit 0 "more data" clear: instantaneous speed present
        out["speed_kmh"] = struct.unpack_from("<H", v, i)[0] / 100
        i += 2
    if f & 2:
        i += 2  # average speed
    if f & 4:
        out["cadence"] = struct.unpack_from("<H", v, i)[0] / 2
        i += 2
    if f & 8:
        i += 2  # average cadence
    if f & 16:
        i += 3  # total distance
    if f & 32:
        i += 2  # resistance level
    if f & 64:
        out["power"] = max(0, struct.unpack_from("<h", v, i)[0])
        i += 2
    if f & 128:
        i += 2  # average power
    if f & 256:
        i += 5  # expended energy
    if f & 512:
        out["hr"] = v[i]
        i += 1
    return out


def parse_cycling_power(data: bytes) -> dict:
    """Cycling Power Measurement (0x2A63) -> {power, crank?: (cumulative revolutions, last event time 1/1024 s)}."""
    v = bytes(data)
    f = struct.unpack_from("<H", v, 0)[0]
    out: dict = {"power": max(0, struct.unpack_from("<h", v, 2)[0])}
    i = 4
    if f & 1:
        i += 1  # pedal power balance
    if f & 4:
        i += 2  # accumulated torque
    if f & 16:
        i += 6  # wheel revolutions (u32) and last wheel event time (u16)
    if f & 32 and len(v) >= i + 4:
        out["crank"] = struct.unpack_from("<HH", v, i)
    return out


class CrankCadence:
    """Cadence from cumulative crank revolutions and the last crank event time (1/1024 s), both rolling over
    at 65536. Notifications repeat the same event while the crank is still: after COAST_S that reads 0."""
    COAST_S = 2.0

    def __init__(self):
        self.prev: tuple[int, int] | None = None
        self.moved = 0.0
        self.rpm = 0

    def feed(self, revs: int, t1024: int, now: float) -> int | None:
        prev = self.prev
        if prev is None:
            self.prev, self.moved = (revs, t1024), now
            return None
        dr, dt = (revs - prev[0]) & 0xFFFF, (t1024 - prev[1]) & 0xFFFF
        if dr == 0 or dt == 0:
            if now - self.moved > self.COAST_S:
                self.rpm = 0
                return 0
            return None
        self.prev, self.moved = (revs, t1024), now
        rpm = round(60 * dr * 1024 / dt)
        if rpm > 250:  # a gap long enough to roll the event time over: skip this one
            return None
        self.rpm = rpm
        return rpm


def parse_hr_measurement(data: bytes) -> int:
    v = bytes(data)
    return struct.unpack_from("<H", v, 1)[0] if v[0] & 1 else v[1]


def cp_request_control() -> bytes:
    return bytes([OP_REQUEST_CONTROL])


def cp_start() -> bytes:
    return bytes([OP_START])


def cp_target_power(watts: float) -> bytes:
    w = max(0, min(2000, int(round(watts))))
    return bytes([OP_TARGET_POWER, w & 255, (w >> 8) & 255])


def cp_simulation(grade_pct: float, gear: int = NEUTRAL_GEAR) -> bytes:
    """Wind 0, grade in 0.01 % (signed), Crr 0.0040, Cw 0.51 kg/m, scaled for the virtual gear.

    Virtual shifting on a trainer with one fixed real gear: in a gear k times the neutral one the
    rider must push k times the force at the same cadence, against a road moving k times faster.
    With the trainer's sim force m*g*(grade + crr) + 0.5*cw*v^2 that is grade*k, crr*k, cw*k^3.
    Neutral (gear 12) sends exactly the plain bytes. Crr and Cw are one byte each, so they clamp."""
    k = gear_factor(gear)
    g = int(round(max(GRADE_MIN, min(GRADE_MAX, grade_pct * k)) * 100)) & 0xFFFF  # the range the app sends anyway
    crr = max(1, min(255, int(round(40 * k))))
    cw = max(1, min(255, int(round(51 * k ** 3))))
    return bytes([OP_SIMULATION, 0, 0, g & 255, (g >> 8) & 255, crr, cw])


def cp_resistance(level: float) -> bytes:
    """Set Target Resistance Level (FTMS 1.0: UINT8, unitless, resolution 0.1, so 0..25.5)."""
    v = max(0, min(255, int(round(level * 10))))
    return bytes([OP_TARGET_RESISTANCE, v])


def cp_command(cmd: dict, gear: int = NEUTRAL_GEAR) -> bytes:
    """{'k': 'erg', 'w': 200}, {'k': 'sim', 'g': 2.5} or {'k': 'res', 'r': 8.5} -> control point bytes.
    The virtual gear only changes grade (sim) commands."""
    if cmd["k"] == "erg":
        return cp_target_power(cmd["w"])
    if cmd["k"] == "res":
        return cp_resistance(cmd["r"])
    return cp_simulation(cmd["g"], gear)


def cp_response_needs_control(data: bytes) -> bool:
    """True when the trainer answered 'control not permitted' (it lost or never gave us control)."""
    v = bytes(data)
    return len(v) >= 3 and v[0] == OP_RESPONSE and v[2] == RESULT_CONTROL_NOT_PERMITTED
