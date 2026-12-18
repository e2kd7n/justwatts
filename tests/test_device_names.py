"""The rider's own names for devices: kept by address, shown in status, sources and scans, survive a restart."""
import json

import pytest

from justwatts import ftms
from justwatts.devices import DeviceHub

from test_ftms_devices import FakeBle, until


@pytest.fixture
def hub(tmp_path):
    ble = FakeBle()
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    h.start()
    yield h, ble, tmp_path
    h.stop()


def test_rename_shows_everywhere_and_survives_a_restart(hub):
    h, ble, tmp = hub
    ble.advertise("AA", "KICKR 1A2B", [ftms.FTMS_SERVICE])
    h.connect("trainer", "AA", "KICKR 1A2B")
    until(lambda: h.mode == "ble", "connected")
    assert h.rename("trainer", "  My   KICKR ") == {"name": "My KICKR", "device_name": "KICKR 1A2B"}
    st = h.status()
    assert st["trainer_name"] == "My KICKR" and st["device_names"]["trainer"] == "KICKR 1A2B"
    assert [s["name"] for s in st["sources"]["list"]] == ["My KICKR"] and h.source_name("trainer") == "My KICKR"
    assert [(d["name"], d["device_name"]) for d in h.scan("trainer", 0.1)] == [("My KICKR", "KICKR 1A2B")]
    assert json.loads((tmp / "devices.json").read_text())["names"] == {"AA": "My KICKR"}
    h.stop()
    h2 = DeviceHub(tmp / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    h2.start()
    try:
        until(lambda: h2.mode == "ble", "reconnected")
        assert h2.status()["trainer_name"] == "My KICKR"
        h2.disconnect("trainer")
        h2.connect("trainer", "AA", "KICKR 1A2B")  # connecting again by its own name keeps the rider's name
        assert h2.status()["trainer_name"] == "My KICKR"
        assert h2.rename("trainer", "") == {"name": "KICKR 1A2B", "device_name": "KICKR 1A2B"}  # cleared: its own name
        assert h2.names == {} and h2.rename("trainer", "KICKR 1A2B")["name"] == "KICKR 1A2B" and h2.names == {}
    finally:
        h2.stop()


def test_rename_needs_a_connected_device(hub):
    h, ble, tmp = hub
    with pytest.raises(RuntimeError, match="no power connected"):
        h.rename("power", "Spider")
    h.connect("hr", "HH", "Strap")
    assert h.rename("hr", "x" * 60)["name"] == "x" * 40
