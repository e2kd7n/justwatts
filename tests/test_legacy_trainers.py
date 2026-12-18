"""Trainers without FTMS: a Wahoo KICKR on its own control protocol (2014-2016 and older firmware), and a trainer
with only Cycling Power (power and cadence, no control). Fake bleak with GATT services."""
import struct
import time
from types import SimpleNamespace

import pytest

from justwatts import ftms
from justwatts.devices import DeviceHub

from test_ftms_devices import FakeBle, until


# ---------- codecs (bytes as GoldenCheetah's BT40Device sends them) ----------
def test_wahoo_command_bytes():
    assert ftms.wahoo_erg(200) == bytes([0x42, 0xC8, 0x00])
    assert ftms.wahoo_erg(300) == bytes([0x42, 0x2C, 0x01])
    assert ftms.wahoo_grade(0) == bytes([0x46, 0x00, 0x80])
    assert ftms.wahoo_grade(5) == bytes([0x46]) + struct.pack("<H", round(1.05 * 32768))
    assert ftms.wahoo_grade(-10) == bytes([0x46]) + struct.pack("<H", round(0.9 * 32768))
    assert ftms.wahoo_rider(84, 0.004, 0.51) == bytes([0x43]) + struct.pack("<HHH", 8400, 40, 510)
    assert ftms.wahoo_wind(0) == bytes([0x47]) + struct.pack("<H", 32768)
    assert ftms.wahoo_wheel(2100) == bytes([0x48, 0x08, 0x52])
    assert ftms.wahoo_level(0) == bytes([0x41, 0]) and ftms.wahoo_level(25) == bytes([0x41, 9])


def test_wahoo_commands_send_the_setup_only_when_it_changes():
    r12 = ftms.wahoo_rider(84, 0.004, 0.51)
    assert ftms.wahoo_commands({"k": "sim", "g": 2}, 12, 84, None) == [r12, ftms.wahoo_grade(2)]
    assert ftms.wahoo_commands({"k": "sim", "g": 3}, 12, 84, r12) == [ftms.wahoo_grade(3)]
    k = ftms.gear_factor(14)
    out = ftms.wahoo_commands({"k": "sim", "g": 3}, 14, 84, r12)  # a harder virtual gear: steeper, more drag
    assert out[0][0] == 0x43 and out[1] == ftms.wahoo_grade(3 * k)
    assert ftms.wahoo_commands({"k": "erg", "w": 150}, 12, 84, r12) == [ftms.wahoo_erg(150)]


def test_cycling_power_wheel_speed():
    d = ftms.parse_cycling_power(struct.pack("<Hh", 0x10, 210) + struct.pack("<IH", 1000, 2048))
    assert d == {"power": 210, "wheel": (1000, 2048)}
    w = ftms.WheelSpeed(2.1)
    assert w.feed(1000, 2048, 0.0) is None
    assert w.feed(1004, 4096, 1.0) == pytest.approx(30.24)  # 4 revs x 2.1 m in 1 s
    assert w.feed(1004, 4096, 2.0) is None                  # no new event yet
    assert w.feed(1004, 4096, 4.5) == 0.0                   # stopped


# ---------- the hub against a fake KICKR ----------
CPS_M, WAHOO = ftms.CPS_MEASUREMENT, ftms.WAHOO_TRAINER


def services(*svcs):
    return [SimpleNamespace(uuid=u, characteristics=[SimpleNamespace(uuid=c) for c in chars]) for u, chars in svcs]


@pytest.fixture
def rig(tmp_path):
    ble = FakeBle()
    gatt = {}
    orig = ble.BleakClient.__init__

    def init(self, address, *a, **kw):
        orig(self, address, *a, **kw)
        self.services = gatt.get(address)
    ble.BleakClient.__init__ = init
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    h.start()
    yield h, ble, gatt
    h.stop()


def client(ble, address):
    return [c for c in ble.clients if c.address == address and c.is_connected][-1]


def test_kickr_without_ftms_is_driven_with_wahoo_commands(rig):
    h, ble, gatt = rig
    gatt["KK"] = services((ftms.CPS_SERVICE, [CPS_M, WAHOO, ftms.uuid16(0x2A65)]), (ftms.uuid16(0x180A), [ftms.uuid16(0x2A26)]))
    h.want({"k": "erg", "w": 180})
    h.connect("trainer", "KK", "KICKR 1234")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "KK")
    until(lambda: ftms.wahoo_erg(180) in c.writes, "ERG target")
    assert h.tproto == "wahoo" and h.status()["trainer_protocol"] == "wahoo" and h.status()["trainer_control"] is True
    assert c.writes[:3] == [ftms.WAHOO_UNLOCK, ftms.wahoo_wheel(), ftms.wahoo_wind(0)]
    assert WAHOO in c.notify and CPS_M in c.notify
    assert not any(w[:1] in (b"\x00", b"\x07") for w in c.writes)  # no FTMS control point bytes
    # grade: the setup (simulation mode) first, then the grade; the next grade alone
    h.settings = lambda: {"weight": 70}
    h.want({"k": "sim", "g": 4})
    until(lambda: ftms.wahoo_grade(4) in c.writes, "grade")
    i = c.writes.index(ftms.wahoo_grade(4))
    assert c.writes[i - 1] == ftms.wahoo_rider(79, 0.004, 0.51)
    h.want({"k": "sim", "g": 5})
    until(lambda: ftms.wahoo_grade(5) in c.writes, "grade 5")
    assert c.writes.count(ftms.wahoo_rider(79, 0.004, 0.51)) == 1
    # ERG, then grade again: the setup is resent (it is what switches the KICKR back to simulation)
    h.want({"k": "erg", "w": 200})
    until(lambda: ftms.wahoo_erg(200) in c.writes, "ERG 200")
    h.want({"k": "sim", "g": 1})
    until(lambda: ftms.wahoo_grade(1) in c.writes, "grade 1")
    assert c.writes.count(ftms.wahoo_rider(79, 0.004, 0.51)) == 2
    # level
    h.want({"k": "res", "r": 12.5})
    until(lambda: bytes([0x41, 4]) in c.writes or bytes([0x41, 5]) in c.writes, "level")
    # data: power and speed from Cycling Power (no crank data on a KICKR: cadence comes from elsewhere)
    c.notify[CPS_M](None, bytearray(struct.pack("<Hh", 0x10, 222) + struct.pack("<IH", 500, 0)))
    c.notify[CPS_M](None, bytearray(struct.pack("<Hh", 0x10, 224) + struct.pack("<IH", 504, 2048)))
    assert h.r.power == 224 and h.r.speed > 25 and h.r.cadence == 0


def test_kickr_drop_and_reconnect_resends_the_setup(rig):
    h, ble, gatt = rig
    gatt["KK"] = services((ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    h.want({"k": "sim", "g": 2})
    h.connect("trainer", "KK", "KICKR")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "KK")
    until(lambda: ftms.wahoo_grade(2) in c.writes, "grade")
    c.drop()
    until(lambda: h.mode == "ble" and client(ble, "KK") is not c, "reconnected")
    c2 = client(ble, "KK")
    until(lambda: ftms.wahoo_grade(2) in c2.writes, "grade after reconnect")
    assert any(w[0] == 0x43 for w in c2.writes)


def test_wahoo_write_failures_are_retried(rig):
    h, ble, gatt = rig
    gatt["KK"] = services((ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    h.connect("trainer", "KK", "KICKR")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "KK")
    real, fails = c.write_gatt_char, [2]

    async def flaky(uuid, data, response=True):
        if fails[0] > 0:
            fails[0] -= 1
            raise OSError("write failed")
        await real(uuid, data, response)
    c.write_gatt_char = flaky
    h.want({"k": "erg", "w": 150})
    until(lambda: ftms.wahoo_erg(150) in c.writes, "sent after retries")
    assert h.stats["cp_retries"] >= 2


def test_cycling_power_only_trainer_reads_power_and_sends_nothing(rig):
    h, ble, gatt = rig
    gatt["PP"] = services((ftms.CPS_SERVICE, [CPS_M]))
    h.want({"k": "erg", "w": 180})
    h.connect("trainer", "PP", "Old trainer")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "PP")
    time.sleep(0.1)
    assert h.tproto == "cps" and c.writes == [] and h.status()["trainer_control"] is False
    c.notify[CPS_M](None, bytearray(struct.pack("<Hh", 0x20, 150) + struct.pack("<HH", 10, 1000)))
    c.notify[CPS_M](None, bytearray(struct.pack("<Hh", 0x20, 155) + struct.pack("<HH", 11, 1683)))
    assert (h.r.power, h.r.cadence) == (155, 90)


def test_ftms_wins_when_a_trainer_has_both(rig):
    h, ble, gatt = rig
    gatt["NN"] = services((ftms.FTMS_SERVICE, [ftms.INDOOR_BIKE_DATA, ftms.CONTROL_POINT]), (ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    h.connect("trainer", "NN", "KICKR v5")
    until(lambda: h.mode == "ble", "connected")
    assert h.tproto == "ftms" and client(ble, "NN").writes[:2] == [b"\x00", b"\x07"]


def test_no_trainer_service_is_an_error_and_retried(rig):
    h, ble, gatt = rig
    gatt["XX"] = services((ftms.HR_SERVICE, [ftms.HR_MEASUREMENT]))
    h.connect("trainer", "XX", "Strap")
    until(lambda: h.error and "no trainer service" in h.error, "error")
    assert h.mode == "wait"


def test_trainer_scan_lists_kickrs_without_ftms(rig):
    h, ble, gatt = rig
    ble.advertise("AA", "Zwift Hub", [ftms.FTMS_SERVICE], -50)
    ble.advertise("KK", "KICKR 1234", [ftms.CPS_SERVICE], -60)
    ble.advertise("K2", "KICKR 9", [], -70)          # some adverts carry no service list
    ble.advertise("HR", "HRM", [ftms.HR_SERVICE])
    got = {d["name"]: d.get("note") for d in h.scan("trainer", 0.1)}
    assert got == {"Zwift Hub": "FTMS", "KICKR 1234": "Wahoo or power only", "KICKR 9": "Wahoo"}


# ---------- Tacx FE-C over Bluetooth ----------
def test_fec_frames():
    f = ftms.fec_target_power(200)
    assert f[:4] == bytes([0xA4, 9, 0x4F, 5]) and f[4:12] == bytes([0x31, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x20, 0x03])
    ck = 0
    for b in f[:-1]:
        ck ^= b
    assert f[-1] == ck and len(f) == 13
    assert ftms.fec_track(0)[4:12] == bytes([0x33, 0xFF, 0xFF, 0xFF, 0xFF, 0x20, 0x4E, 80])  # 20000, Crr 0.004
    assert ftms.fec_track(-5)[9:11] == struct.pack("<H", 19500)
    assert ftms.fec_wind(0.51)[4:12] == bytes([0x32, 0xFF, 0xFF, 0xFF, 0xFF, 51, 127, 100])
    assert ftms.fec_resistance(12.5)[11] == 100
    assert ftms.parse_fec_page(bytes([0x19, 7, 88, 0, 0, 0x2C, 0x31, 0])) == {"cadence": 88, "power": 300}
    assert ftms.parse_fec_page(bytes([0x10, 25, 0, 0, 0x10, 0x27, 140, 0])) == {"speed_kmh": 36.0, "hr": 140}


def test_tacx_fec_trainer(rig):
    from justwatts import ant
    h, ble, gatt = rig
    gatt["TX"] = services((ftms.TACX_SERVICE, [ftms.TACX_TX, ftms.TACX_RX]), (ftms.CPS_SERVICE, [CPS_M]))
    h.want({"k": "erg", "w": 210})
    h.connect("trainer", "TX", "Tacx Neo 2")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "TX")
    until(lambda: ftms.fec_target_power(210) in c.writes, "ERG")
    assert h.tproto == "fec"
    h.want({"k": "sim", "g": 3})
    until(lambda: ftms.fec_track(3) in c.writes, "grade")
    assert ftms.fec_wind(0.51) in c.writes
    frame = ant.message(ant.MSG_BROADCAST, [5, 0x19, 1, 91, 0, 0, 0xFA, 0x00, 0])
    c.notify[ftms.TACX_TX](None, bytearray(frame[:6]))   # split across notifications
    c.notify[ftms.TACX_TX](None, bytearray(frame[6:]))
    assert (h.r.power, h.r.cadence) == (250, 91)


def test_kickr_grade_waits_for_the_simulation_setup_answer(rig):
    """A 2015 KICKR refused a grade sent right after the setup (GATT error 0x80, busy): the grade waits for
    the setup's answer (01 43), and still goes when a trainer never answers."""
    h, ble, gatt = rig
    gatt["KK"] = services((ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    h.backoff = 1.0  # the answer wait is a real second here
    h.want({"k": "erg", "w": 180})
    h.connect("trainer", "KK", "KICKR 1A2B")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "KK")
    until(lambda: ftms.wahoo_erg(180) in c.writes, "ERG target")
    h.settings = lambda: {"weight": 70}
    rider = ftms.wahoo_rider(79, 0.004, 0.51)
    h.want({"k": "sim", "g": 3})
    until(lambda: rider in c.writes, "setup")
    time.sleep(0.3)
    assert ftms.wahoo_grade(3) not in c.writes  # held back until the KICKR answers
    h._loop.call_soon_threadsafe(c.notify[WAHOO], None, bytearray(b"\x01\x43"))
    until(lambda: ftms.wahoo_grade(3) in c.writes, "grade after the answer", t=0.5)
    # a trainer that never answers: the grade still goes, about a second later
    h.want({"k": "erg", "w": 150})
    until(lambda: ftms.wahoo_erg(150) in c.writes, "ERG 150")
    h.want({"k": "sim", "g": 2})
    until(lambda: ftms.wahoo_grade(2) in c.writes, "grade without an answer", t=3)


def test_smart_bikes_are_listed_as_trainers_and_marked_untested(rig):
    h, ble, gatt = rig
    ble.advertise("B1", "KICKR BIKE 1A2B", [ftms.FTMS_SERVICE])
    ble.advertise("B2", "Tacx Neo Bike 0042", [ftms.TACX_SERVICE])
    ble.advertise("B3", "SB20 0007", [ftms.FTMS_SERVICE])
    ble.advertise("T1", "Zwift Hub", [ftms.FTMS_SERVICE])
    notes = {d["name"]: d["note"] for d in h.scan("trainer", 0.1)}
    assert notes["KICKR BIKE 1A2B"] == "FTMS · smart bike (untested)"
    assert notes["Tacx Neo Bike 0042"] == "Tacx FE-C · smart bike (untested)"
    assert notes["SB20 0007"] == "FTMS · smart bike (untested)" and notes["Zwift Hub"] == "FTMS"
