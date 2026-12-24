"""Wahoo KICKR Headwind: connect, manual mode then the speed, off; the fan's own reports; the ride engine sets
the speed from Settings (heart rate, power, speed, a fixed level, off), in steps, and not while stopped."""
import time
from types import SimpleNamespace

import pytest

from justwatts import ftms
from justwatts.devices import DeviceHub
from justwatts.engine import RideEngine

from test_ftms_devices import FakeBle, until
from test_legacy_trainers import client, services


def test_headwind_bytes():
    assert ftms.headwind_speed(42) == bytes([2, 42, 0, 0]) and ftms.headwind_speed(140)[1] == 100
    assert ftms.parse_headwind(bytes([0xFD, 0x01, 30, 4])) == {"speed": 30, "mode": "manual"}
    assert ftms.parse_headwind(bytes([0xFE, 0x02, 1, 30])) == {}


@pytest.fixture
def rig(tmp_path):
    ble, gatt = FakeBle(), {}
    real = ble.BleakClient

    class C(real):
        def __init__(self, address, **kw):
            super().__init__(address, **kw)
            self.services = gatt.get(address)
            self.responses = []

        async def write_gatt_char(self, uuid, data, response=True):
            self.responses.append(response)
            await super().write_gatt_char(uuid, data, response)
    ble.BleakClient = C
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    h.start()
    yield h, ble, gatt
    h.stop()


def test_headwind_scan_connect_and_speed(rig):
    h, ble, gatt = rig
    ble.advertise("FF", "HEADWIND 1A2B", [])  # advertises by name only
    ble.advertise("XX", "Some speaker", [])
    assert [d["name"] for d in h.scan("fan", 0.1)] == ["HEADWIND 1A2B"]
    gatt["FF"] = services((ftms.HEADWIND_SERVICE, [ftms.HEADWIND_CTRL]))
    h.connect("fan", "FF", "HEADWIND 1A2B")
    until(lambda: h.fan_state == "connected", "fan connected")
    c = client(ble, "FF")
    h.fan_set(40)
    until(lambda: ftms.headwind_speed(40) in c.writes, "speed")
    assert c.writes[c.writes.index(ftms.headwind_speed(40)) - 1] == ftms.HEADWIND_MANUAL
    h.fan_set(55)
    until(lambda: ftms.headwind_speed(55) in c.writes, "speed 55")
    assert c.writes.count(ftms.HEADWIND_MANUAL) == 1  # already in manual mode
    h.fan_set(0)
    until(lambda: c.writes[-1] == ftms.HEADWIND_OFF, "off")
    h.fan_set(30)
    until(lambda: c.writes[-1] == ftms.headwind_speed(30), "on again")
    assert c.writes.count(ftms.HEADWIND_MANUAL) == 2  # back to manual from off
    h._loop.call_soon_threadsafe(c.notify[ftms.HEADWIND_CTRL], None, bytearray([0xFD, 0x01, 30, 4]))
    until(lambda: (h.status()["fan"] or {}).get("speed") == 30, "fan report")
    assert h.status()["fan_name"] == "HEADWIND 1A2B" and h.status()["fan"]["mode"] == "manual"


class Hub:
    def __init__(self):
        self.mode, self.trainer, self._wanted, self.sets = "ble", {"address": "KK"}, {"fan": True}, []
        self.r = SimpleNamespace(power=0.0, cadence=90.0, speed=30.0, hr=0, hr_last=0.0, last=0.0)

    def want(self, cmd):
        pass

    def set_gear(self, g):
        pass

    def fan_set(self, v):
        self.sets.append(v)


def test_engine_sets_the_fan_from_settings(tmp_path):
    t = [1000.0]
    hub, st = Hub(), {"ftp": 200, "fanMode": "hr", "fanHr": [100, 160], "fanMin": 20, "ergLead": 0}
    e = RideEngine(hub, tmp_path, lambda _l: None, lambda: st, clock=lambda: t[0], wall=lambda: 1.7e9 + t[0])

    def tick(n=1, **kw):
        for _ in range(n):
            t[0] += 1
            for k, v in kw.items():
                setattr(hub.r, k, v)
            hub.r.last = hub.r.hr_last = t[0]
            e.tick(1.0)
    tick(hr=150)
    assert hub.sets == [0]  # no ride: off
    e.control("load", {"workout": {"name": "T", "text": "20m 70%"}})
    e.control("start", {})
    tick(power=140, hr=100)
    assert hub.sets[-1] == 20  # bottom of the range: the lowest speed
    tick(hr=102)
    assert hub.sets[-1] == 20  # a small change waits
    tick(hr=160)
    assert hub.sets[-1] == 100
    tick(10, hr=161)
    assert hub.sets[-1] == 100
    st["fanMode"] = "power"
    tick(3, power=200)  # the 3 s average
    assert hub.sets[-1] == round(20 + 80 * (1.0 - 0.5) / 0.6)
    st["fanMode"] = "manual"
    st["fanLevel"] = 35
    tick()
    assert hub.sets[-1] == 35
    st["fanMode"] = "off"
    tick()
    assert hub.sets[-1] == 0


def test_the_fan_goes_off_when_the_ride_ends(tmp_path):
    """Asked for after a real ride: ending the ride turns the fan off at once, in every mode, and manual
    mode doesn't turn it back on afterwards."""
    for mode in ("hr", "manual", "power"):
        t = [1000.0]
        hub, st = Hub(), {"ftp": 200, "fanMode": mode, "fanLevel": 60, "fanHr": [100, 160], "fanMin": 20, "ergLead": 0}
        e = RideEngine(hub, tmp_path / mode, lambda _l: None, lambda: st, clock=lambda: t[0], wall=lambda: 1.7e9 + t[0])
        e.control("load", {"workout": {"name": "T", "text": "20m 100%"}})
        e.control("start", {})
        for _ in range(5):
            t[0] += 1
            hub.r.power, hub.r.hr, hub.r.hr_last, hub.r.last = 200, 150, t[0], t[0]
            e.tick(1.0)
        assert hub.sets and hub.sets[-1] > 0, mode
        e.control("end", {})
        assert hub.sets[-1] == 0, mode
        for _ in range(3):
            t[0] += 1
            e.tick(1.0)
        assert hub.sets[-1] == 0, mode  # stays off with no ride open


def test_the_fan_reconnects_when_its_control_is_missing_and_writes_without_response(rig):
    """Seen on a real Headwind: Windows' cached services lacked the control characteristic, so every write
    failed 'not found'. The connect now checks for it (and reconnects), and writes go without response."""
    h, ble, gatt = rig
    gatt["FF"] = services((ftms.HEADWIND_SERVICE, []))  # stale: the control characteristic is missing
    h.connect("fan", "FF", "HEADWIND 1A2B")
    time.sleep(0.3)
    assert h.fan_state != "connected"
    gatt["FF"] = services((ftms.HEADWIND_SERVICE, [ftms.HEADWIND_CTRL]))  # read fresh on the reconnect
    until(lambda: h.fan_state == "connected", "fan connected after a reconnect")
    c = client(ble, "FF")
    h.fan_set(40)
    until(lambda: ftms.headwind_speed(40) in c.writes, "speed")
    assert c.responses and all(r is False for r in c.responses)
