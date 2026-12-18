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
# Wahoo KICKR before FTMS (2014-2016 and older firmware): Wahoo's own trainer control characteristic inside the
# Cycling Power service. Written with response, answers by indication. Encodings as GoldenCheetah's BT40Device.
WAHOO_TRAINER = "a026e005-0a7d-4ab3-97fa-f1500f9feb8b"
WAHOO_UNLOCK = bytes([0x20, 0xEE, 0xFC])  # some firmware wants it before commands; others ignore it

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
    if f & 16 and len(v) >= i + 6:
        out["wheel"] = struct.unpack_from("<IH", v, i)  # cumulative revolutions, last event time 1/2048 s
        i += 6
    elif f & 16:
        i += 6
    if f & 32 and len(v) >= i + 4:
        out["crank"] = struct.unpack_from("<HH", v, i)
    return out


class WheelSpeed:
    """Speed in km/h from cumulative wheel revolutions and the last wheel event time (1/2048 s); a KICKR reports
    its flywheel as a virtual wheel. Same event for COAST_S reads 0."""
    COAST_S = 3.0

    def __init__(self, circumference_m: float = 2.105):
        self.circ = circumference_m
        self.prev: tuple[int, int] | None = None
        self.moved = 0.0
        self.kmh = 0.0

    def feed(self, revs: int, t2048: int, now: float) -> float | None:
        prev = self.prev
        if prev is None:
            self.prev, self.moved = (revs, t2048), now
            return None
        dr, dt = (revs - prev[0]) & 0xFFFFFFFF, (t2048 - prev[1]) & 0xFFFF
        if dr == 0 or dt == 0:
            if now - self.moved > self.COAST_S:
                self.kmh = 0.0
                return 0.0
            return None
        self.prev, self.moved = (revs, t2048), now
        kmh = dr * self.circ / (dt / 2048) * 3.6
        if kmh > 120:
            return None
        self.kmh = round(kmh, 2)
        return self.kmh


# ---------- Wahoo legacy trainer commands (little-endian) ----------
def wahoo_erg(watts: float) -> bytes:
    w = max(0, min(2000, int(round(watts))))
    return bytes([0x42, w & 255, w >> 8])


def wahoo_level(level: float) -> bytes:
    """Resistance level 0..9 (the app's level 0..25 scaled down)."""
    return bytes([0x41, max(0, min(9, int(round(level / 25 * 9))))])


def wahoo_rider(mass_kg: float, crr: float, cw: float) -> bytes:
    """Simulation setup: total mass (kg x100), rolling resistance (x10000), wind resistance kg/m (x1000)."""
    m = max(0, min(65535, int(round(mass_kg * 100))))
    c = max(0, min(65535, int(round(crr * 10000))))
    k = max(0, min(65535, int(round(cw * 1000))))
    return struct.pack("<BHHH", 0x43, m, c, k)


def wahoo_grade(grade_pct: float) -> bytes:
    """Grade: (grade/100 + 1) * 32768, so 0 % is 0x8000."""
    v = max(0, min(65535, int(round((grade_pct / 100 + 1) * 32768))))
    return struct.pack("<BH", 0x46, v)


def wahoo_wind(speed_ms: float = 0.0) -> bytes:
    v = max(0, min(65535, int(round((speed_ms + 32.768) * 1000))))
    return struct.pack("<BH", 0x47, v)


def wahoo_wheel(circumference_mm: float = 2105) -> bytes:
    return struct.pack("<BH", 0x48, max(0, min(65535, int(round(circumference_mm * 10)))))


def wahoo_commands(cmd: dict, gear: int, mass_kg: float, sent_rider: bytes | None) -> list[bytes]:
    """The frames that put this command on a Wahoo trainer. Grade carries the virtual gear like FTMS: grade*k,
    crr*k, cw*k^3 (the rider setup is resent when those change, and when coming from ERG or level)."""
    if cmd["k"] == "erg":
        return [wahoo_erg(cmd["w"])]
    if cmd["k"] == "res":
        return [wahoo_level(cmd["r"])]
    k = gear_factor(gear)
    rider = wahoo_rider(mass_kg, 0.004 * k, 0.51 * k ** 3)
    g = max(GRADE_MIN, min(GRADE_MAX, cmd["g"] * k))
    return ([rider] if rider != sent_rider else []) + [wahoo_grade(g)]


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


# ---------- Tacx FE-C over Bluetooth (Neo, Flux, Vortex/Bushido Smart before FTMS) ----------
# ANT+ FE-C pages carried in ANT serial frames over Tacx's UART service. As GoldenCheetah: commands are
# acknowledged-data frames on channel 5, written without response; data comes as broadcast frames.
TACX_SERVICE = "6e40fec1-b5a3-f393-e0a9-e50e24dcca9e"
TACX_TX = "6e40fec2-b5a3-f393-e0a9-e50e24dcca9e"   # notify: trainer -> app
TACX_RX = "6e40fec3-b5a3-f393-e0a9-e50e24dcca9e"   # write: app -> trainer
FEC_CHANNEL = 5


def _fec_frame(page: list[int]) -> bytes:
    from .ant import MSG_ACKNOWLEDGED, message
    return message(MSG_ACKNOWLEDGED, [FEC_CHANNEL, *page])


def fec_target_power(watts: float) -> bytes:
    v = max(0, min(4000, int(round(watts)))) * 4  # 0.25 W
    return _fec_frame([0x31, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, v & 255, v >> 8])


def fec_track(grade_pct: float, crr: float = 0.004) -> bytes:
    g = max(0, min(40000, int(round((grade_pct + 200) * 100))))  # 0.01 %, offset -200 %
    c = max(0, min(254, int(round(crr / 0.00005))))
    return _fec_frame([0x33, 0xFF, 0xFF, 0xFF, 0xFF, g & 255, g >> 8, c])


def fec_wind(cw: float = 0.51, wind_kmh: float = 0.0) -> bytes:
    k = max(0, min(186, int(round(cw * 100))))  # kg/m x100
    w = max(0, min(254, int(round(wind_kmh + 127))))
    return _fec_frame([0x32, 0xFF, 0xFF, 0xFF, 0xFF, k, w, 100])  # drafting factor 1.00


def fec_resistance(level: float) -> bytes:
    """Basic resistance: the app's level 0..25 as 0..100 % in 0.5 % steps."""
    return _fec_frame([0x30, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, max(0, min(200, int(round(level / 25 * 200))))])


def fec_commands(cmd: dict, gear: int, sent_wind: bytes | None) -> list[bytes]:
    if cmd["k"] == "erg":
        return [fec_target_power(cmd["w"])]
    if cmd["k"] == "res":
        return [fec_resistance(cmd["r"])]
    k = gear_factor(gear)
    wind = fec_wind(0.51 * k ** 3)
    g = max(GRADE_MIN, min(GRADE_MAX, cmd["g"] * k))
    return ([wind] if wind != sent_wind else []) + [fec_track(g, 0.004 * k)]


def parse_fec_page(page: bytes) -> dict:
    """FE-C data page -> {power?, cadence?, speed_kmh?, hr?}: 0x19 trainer data, 0x10 general FE data."""
    out: dict = {}
    if len(page) < 8:
        return out
    if page[0] == 0x19:
        if page[2] != 0xFF:
            out["cadence"] = page[2]
        out["power"] = page[5] | (page[6] & 0x0F) << 8
        if out["power"] == 0xFFF:
            del out["power"]
    elif page[0] == 0x10:
        sp = page[4] | page[5] << 8
        if sp != 0xFFFF:
            out["speed_kmh"] = round(sp / 1000 * 3.6, 2)
        if page[6] not in (0, 0xFF):
            out["hr"] = page[6]
    return out


# ---------- Wahoo KICKR Headwind (fan) ----------
# Not published by Wahoo; as reverse-engineered by kuboschek/watt-a-breeze and amasolov/wahoo-headwind-ble
# (the latter from Wahoo's app, firmware 2.0.43): mode 04 MM (01 off, 04 manual), speed 02 NN (0..100 %),
# state notifications FD 01 <speed %> <mode>.
HEADWIND_SERVICE = "a026ee0c-0a7d-4ab3-97fa-f1500f9feb8b"
HEADWIND_CTRL = "a026e038-0a7d-4ab3-97fa-f1500f9feb8b"
HEADWIND_MANUAL = bytes([0x04, 0x04, 0x00, 0x00])
HEADWIND_OFF = bytes([0x04, 0x01, 0x00, 0x00])
HEADWIND_MODES = {1: "off", 2: "heart rate", 3: "speed", 4: "manual", 5: "standby", 8: "power"}


def headwind_speed(pct: float) -> bytes:
    return bytes([0x02, max(0, min(100, int(round(pct)))), 0x00, 0x00])


def parse_headwind(v: bytes) -> dict:
    """FD 01 <speed> <mode>: the fan's own state report."""
    if len(v) >= 4 and v[0] == 0xFD and v[1] == 0x01:
        return {"speed": v[2], "mode": HEADWIND_MODES.get(v[3], str(v[3]))}
    return {}


# ---------- spin-down calibration ----------
FM_STATUS = uuid16(0x2ADA)  # Fitness Machine Status: spin-down progress comes here
OP_SPIN_DOWN = 0x13
SPIN_STATUS = {1: "speed_up", 2: "done", 3: "failed", 4: "coast"}  # FTMS spin down status (0x14) values


def cp_spin_down() -> bytes:
    """Spin Down Control: start."""
    return bytes([OP_SPIN_DOWN, 0x01])


def parse_spin_response(v: bytes) -> dict:
    """The control point's answer to a spin-down start: the speed band to reach (0.01 km/h units)."""
    if len(v) >= 7 and v[0] == OP_RESPONSE and v[1] == OP_SPIN_DOWN and v[2] == 0x01:
        return {"target_kmh": [round((v[3] | v[4] << 8) / 100, 1), round((v[5] | v[6] << 8) / 100, 1)]}
    return {}


def parse_fm_status(v: bytes) -> dict:
    """Fitness Machine Status: spin-down progress (op 0x14) -> {"state": ...}; anything else {}."""
    if len(v) >= 2 and v[0] == 0x14 and v[1] in SPIN_STATUS:
        return {"state": SPIN_STATUS[v[1]]}
    return {}


def fec_spin_down() -> bytes:
    """FE-C calibration request (page 0x01) asking for a spin-down."""
    return _fec_frame([0x01, 0x80, 0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])


def parse_fec_calibration(page: bytes) -> dict:
    """FE-C calibration pages: 0x02 in progress (speed condition, target speed), 0x01 the result."""
    if len(page) < 8:
        return {}
    if page[0] == 0x02 and page[1] & 0x80:
        cond = page[3] >> 6
        out = {"state": "speed_up" if cond in (0, 1) else "coast"}
        ts = page[4] | page[5] << 8
        if ts != 0xFFFF:
            out["target_kmh"] = [round(ts / 1000 * 3.6, 1)] * 2
        return out
    if page[0] == 0x01:
        t = page[6] | page[7] << 8
        ok = bool(page[1] & 0x80) and t not in (0, 0xFFFF)
        return {"state": "done" if ok else "failed", **({"time_ms": t} if ok else {})}
    return {}

