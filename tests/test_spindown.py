"""Trainer spin-down: FTMS (control point 0x13, progress on Fitness Machine Status) and Tacx FE-C (calibration
pages); refused, with a reason, on a KICKR without FTMS and on a trainer with no control. No targets go out
while it runs (any command would end it), and the target is sent again after."""
import pytest

from justwatts import ant as antp
from justwatts import ftms
from justwatts.devices import DeviceHub

from test_ftms_devices import FakeBle, until
from test_legacy_trainers import CPS_M, WAHOO, client, services


def test_spin_down_bytes():
    assert ftms.cp_spin_down() == b"\x13\x01"
    assert ftms.parse_spin_response(bytes([0x80, 0x13, 0x01, 0xAC, 0x0D, 0x10, 0x0E])) == {"target_kmh": [35.0, 36.0]}
    assert ftms.parse_fm_status(b"\x14\x04") == {"state": "coast"} and ftms.parse_fm_status(b"\x14\x02") == {"state": "done"}
    assert ftms.parse_fm_status(b"\x04") == {}
    f = ftms.fec_spin_down()
    assert f[4] == 0x01 and f[5] == 0x80
    assert ftms.parse_fec_calibration(bytes([0x02, 0x80, 0, 1 << 6, 0x10, 0x27, 0xFF, 0xFF]))["state"] == "speed_up"
    assert ftms.parse_fec_calibration(bytes([0x02, 0x80, 0, 2 << 6, 0xFF, 0xFF, 0xFF, 0xFF])) == {"state": "coast"}
    assert ftms.parse_fec_calibration(bytes([0x01, 0x80, 0, 0xFF, 0xFF, 0xFF, 0x10, 0x27])) == {"state": "done", "time_ms": 10000}
    assert ftms.parse_fec_calibration(bytes([0x01, 0x00, 0, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]))["state"] == "failed"


@pytest.fixture
def rig(tmp_path):
    ble, gatt = FakeBle(), {}
    real = ble.BleakClient

    class C(real):
        def __init__(self, address, **kw):
            super().__init__(address, **kw)
            self.services = gatt.get(address)
    ble.BleakClient = C
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    h.cp_timeout = 0.2
    h.start()
    yield h, ble, gatt
    h.stop()


def test_ftms_spin_down(rig):
    h, ble, gatt = rig
    gatt["AA"] = services((ftms.FTMS_SERVICE, [ftms.INDOOR_BIKE_DATA, ftms.CONTROL_POINT, ftms.FM_STATUS]))
    h.want({"k": "erg", "w": 150})
    h.connect("trainer", "AA", "Hub")
    until(lambda: h.mode == "ble", "connected")
    c = client(ble, "AA")
    until(lambda: ftms.cp_target_power(150) in c.writes, "target")
    assert h.start_spindown()["state"] in ("starting", "speed_up")
    assert ftms.cp_spin_down() in c.writes
    h._loop.call_soon_threadsafe(h._on_cp_response, bytes([0x80, 0x13, 0x01, 0xAC, 0x0D, 0x10, 0x0E]))
    until(lambda: h.status()["spindown"].get("target_kmh") == [35.0, 36.0], "speed band")
    n = len(c.writes)
    h.want({"k": "erg", "w": 200})
    h._loop.call_soon_threadsafe(c.notify[ftms.FM_STATUS], None, bytearray(b"\x14\x04"))
    until(lambda: h.spindown["state"] == "coast", "coast")
    assert ftms.cp_target_power(200) not in c.writes[n:]  # held back during the spin-down
    h._loop.call_soon_threadsafe(c.notify[ftms.FM_STATUS], None, bytearray(b"\x14\x02"))
    until(lambda: h.spindown["state"] == "done", "done")
    until(lambda: ftms.cp_target_power(200) in c.writes, "target again after")


def test_tacx_spin_down(rig):
    h, ble, gatt = rig
    gatt["TT"] = services((ftms.TACX_SERVICE, [ftms.TACX_TX, ftms.TACX_RX]))
    h.connect("trainer", "TT", "Tacx")
    until(lambda: h.mode == "ble" and h.tproto == "fec", "connected")
    c = client(ble, "TT")
    h.start_spindown()
    assert ftms.fec_spin_down() in c.writes and h.spindown["state"] == "speed_up"

    def page(p):  # an FE-C broadcast over the Tacx characteristic
        return antp.message(antp.MSG_BROADCAST, [ftms.FEC_CHANNEL, *p])
    h._loop.call_soon_threadsafe(c.notify[ftms.TACX_TX], None, bytearray(page([0x02, 0x80, 0, 2 << 6, 0xFF, 0xFF, 0xFF, 0xFF])))
    until(lambda: h.spindown["state"] == "coast", "coast")
    h._loop.call_soon_threadsafe(c.notify[ftms.TACX_TX], None, bytearray(page([0x01, 0x80, 0, 0xFF, 0xFF, 0xFF, 0x10, 0x27])))
    until(lambda: h.spindown["state"] == "done" and h.spindown["time_ms"] == 10000, "done")


def test_spin_down_refused_with_a_reason(rig):
    h, ble, gatt = rig
    with pytest.raises(RuntimeError, match="Connect the trainer"):
        h.start_spindown()
    gatt["KK"] = services((ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    h.connect("trainer", "KK", "KICKR")
    until(lambda: h.mode == "ble" and h.tproto == "wahoo", "connected")
    with pytest.raises(RuntimeError, match="Wahoo app or an ELEMNT"):
        h.start_spindown()
