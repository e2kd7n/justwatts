"""ANT+ scans name devices by maker and flag a trainer's own power broadcast; batteries are read from ANT+
common pages and the Bluetooth Battery Service, shown per device and logged when they run low."""
import asyncio
import json
import time
from types import SimpleNamespace

from justwatts import ant
from justwatts.devices import DeviceHub

from fake_ant import FakeStick
from test_ant import make_hub, p10
from test_ftms_devices import until


def page50(maker, model=1):
    return bytes([0x50, 0xFF, 0xFF, 1, maker & 255, maker >> 8, model & 255, model >> 8])


def page52(status, volts):
    coarse, frac = int(volts), round((volts - int(volts)) * 256)
    return bytes([0x52, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, frac, status << 4 | coarse])


def test_common_pages():
    assert ant.common_page(ant.POWER_TYPE, page50(29)) == {"maker": 29}
    assert ant.maker_name(29) == "power2max" and ant.maker_name(32) == "Wahoo" and ant.maker_name(999) == "maker 999"
    assert ant.common_page(ant.POWER_TYPE, page52(4, 2.5)) == {"battery": {"status": "low", "volts": 2.5, "pct": None}}
    assert ant.common_page(ant.POWER_TYPE, p10(1, 0, 0)) == {}
    # heart rate: page 2 (manufacturer), page 7 (battery: level %, voltage, status); the top bit toggles
    assert ant.common_page(ant.HR_TYPE, bytes([0x82, 123, 0, 0, 0, 0, 0, 60])) == {"maker": 123}
    assert ant.common_page(ant.HR_TYPE, bytes([0x07, 80, 128, 0x22, 0, 0, 0, 60])) == \
        {"battery": {"status": "good", "volts": 2.5, "pct": 80}}


def scan_one(tmp_path, number, page):
    """Scan with one sensor in range (the fake stick's scan channel locks onto the first it hears)."""
    stick = FakeStick()
    stick.sensor(ant.POWER_TYPE, number).page = page
    h = make_hub(tmp_path, stick)
    h.start()
    try:
        for _ in range(8):
            found = h.scan("power", 0.4)
            if found and (found[0]["maker"] or page[0] != 0x50):
                return found[0]
        return found[0] if found else None
    finally:
        h.stop()


def test_scan_names_makers_and_flags_the_trainer_broadcast(tmp_path):
    d = scan_one(tmp_path, 46000, page50(29))
    assert d["name"] == "power2max power meter 46000" and not d["trainer_broadcast"]
    assert json.loads((tmp_path / "devices.json").read_text())["makers"] == {"ant:11:46000:5": 29}
    assert scan_one(tmp_path / "b", 300, p10(1, 0, 0))["name"] == "ANT+ power meter 300"
    k = scan_one(tmp_path / "c", 47000, bytes([0x11, 1, 0, 0, 0, 0, 0, 0]))  # wheel torque: a trainer
    assert k["trainer_broadcast"] and k["name"] == "Trainer power 47000 (not a power meter)"


def test_ant_battery_and_a_maker_learned_while_connected(tmp_path):
    stick = FakeStick()
    pm = stick.sensor(ant.POWER_TYPE, 46001)
    pm.page = p10(1, 0, 0)
    h = make_hub(tmp_path, stick)
    logs = []
    h.log = logs.append
    h.start()
    try:
        h.connect("power", "ant:11:46001:5", "ANT+ power meter 46001")
        until(lambda: h.r.power is not None and h.power_state == "connected", "power connected")
        pm.send(page50(29), page52(2, 3.0))
        until(lambda: h.battery.get("power"), "battery")
        assert h.status()["battery"]["power"]["status"] == "good"
        assert h.makers == {"ant:11:46001:5": 29}
        assert h.power["name"] == "power2max power meter 46001"  # named once its maker page came round
        pm.send(page52(5, 2.4))
        until(lambda: h.battery["power"]["status"] == "critical", "critical")
        assert any("battery critical" in x for x in logs)
        h.disconnect("power")
        assert "power" not in h.status()["battery"]
    finally:
        h.stop()


def test_ble_battery_service(tmp_path):
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=False, ant_enabled=False)
    h.hr = {"address": "HH", "name": "Strap"}
    h._wanted["hr"] = True
    logs = []
    h.log = logs.append

    class C:
        services = [SimpleNamespace(characteristics=[SimpleNamespace(uuid=DeviceHub.BATTERY_LEVEL)])]
        notify = {}

        async def read_gatt_char(self, u):
            return bytearray([15])

        async def start_notify(self, u, cb):
            self.notify[u] = cb

    c = C()
    asyncio.run(h._ble_battery("hr", c))
    assert h.status()["battery"]["hr"]["pct"] == 15 and h.battery["hr"]["status"] == "low"
    assert any("Strap: battery low (15 %)" in x for x in logs)
    c.notify[DeviceHub.BATTERY_LEVEL](None, bytearray([90]))
    assert h.battery["hr"]["status"] == "good"
    asyncio.run(h._ble_battery("hr", SimpleNamespace(services=[])))  # no Battery Service: nothing, no error


def test_a_missing_stick_is_logged_once_per_change(tmp_path):
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=False, ant_enabled=False)
    logs = []
    h.log = logs.append
    for s in ("opening", "missing", "opening", "missing", "opening", "missing", "ok", "opening", "missing"):
        h._on_ant_state("stick", s)
    assert logs == ["ANT+ stick: missing", "ANT+ stick: missing"]
