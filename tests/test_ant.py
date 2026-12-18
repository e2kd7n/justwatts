"""ANT+ codecs, the stick driver against a fake stick, and the hub's per-reading sources."""
import json
import time

import pytest

from justwatts import ant
from justwatts.antradio import AntRadio
from justwatts.devices import DeviceHub

from fake_ant import FakeStick

KEY = [1, 2, 3, 4, 5, 6, 7, 8]  # tests never need the real network key


def until(fn, what, t=5):
    t0 = time.time()
    while not fn():
        if time.time() - t0 > t:
            raise AssertionError("timeout: " + what)
        time.sleep(0.01)


def p10(ev, acc, inst, cad=90):
    return bytes([0x10, ev & 0xFF, 0xFF, cad, acc & 0xFF, acc >> 8 & 0xFF, inst & 0xFF, inst >> 8])


def p12(ev, ticks, period, torque, cad=0xFF):
    return bytes([0x12, ev & 0xFF, ticks & 0xFF, cad, period & 0xFF, period >> 8 & 0xFF, torque & 0xFF, torque >> 8 & 0xFF])


def hrp(count, hr, page=4):
    return bytes([page, 0, 0, 0, 0, 0, count & 0xFF, hr])


# ---------- framing ----------
def test_message_checksum_and_parser_resync():
    m = ant.message(ant.MSG_OPEN, [1])
    assert m == bytes([0xA4, 1, 0x4B, 1, 0xA4 ^ 1 ^ 0x4B ^ 1])
    bad = bytearray(ant.message(ant.MSG_CLOSE, [2]))
    bad[-1] ^= 0xFF
    p = ant.Parser()
    stream = b"\x00\x13" + bytes(bad) + m + ant.message(ant.MSG_BROADCAST, list(range(9)))
    got = p.feed(stream[:7]) + p.feed(stream[7:])  # split mid-message
    assert got == [(0x4B, bytes([1])), (0x4E, bytes(range(9)))]
    assert p.bad == 1


def test_extended_channel_id_and_addresses():
    payload = bytes([3, *range(8), 0x80, 0x39, 0x30, 11, 5])
    assert ant.channel_id(payload) == (12345, 11, 5)
    assert ant.channel_id(payload[:9]) is None
    assert ant.address(11, 12345, 5) == "ant:11:12345:5"
    assert ant.parse_address("ant:11:12345:5") == (11, 12345, 5)
    for bad in ("AA:BB", "ant:11:0:5", "ant:x:1:1", "ant:11:70000:1"):
        assert ant.parse_address(bad) is None


# ---------- heart rate ----------
def test_hr_decoder_reads_computed_hr_and_drops_a_strap_off_the_chest():
    d = ant.HRDecoder()
    assert d.feed(hrp(1, 140), 0.0) == {"hr": 140}
    assert d.feed(hrp(2, 141), 0.5) == {"hr": 141}
    assert d.feed(hrp(2, 141), 4.0) == {"hr": 141}   # same beat, still recent
    assert d.feed(hrp(2, 141), 6.0) == {}             # no new beat for 5 s: not a heartbeat any more
    assert d.feed(hrp(3, 0), 6.5) == {}               # 0 = invalid
    assert d.feed(hrp(4, 150, page=0x84), 7.0) == {"hr": 150}  # toggle bit set


# ---------- power ----------
def test_power_page_averages_over_events_and_rolls_over():
    d = ant.PowerDecoder()
    assert d.feed(p10(10, 65000, 250), 0.0) == {"power": 250, "cadence": 90}
    # two events since the last page we saw (one missed), accumulated power rolled over 65536
    assert d.feed(p10(12, (65000 + 420) & 0xFFFF, 230), 0.5) == {"power": 210, "cadence": 90}
    # accumulated power jumped more than any rider makes in one event (a gap we did not see): instantaneous
    assert d.feed(p10(13, (65000 + 420 + 9000) & 0xFFFF, 240), 1.0)["power"] == 240
    d2 = ant.PowerDecoder()
    d2.feed(p10(254, 100, 200), 0)
    assert d2.feed(p10(1, 700, 210), 0.5)["power"] == 200  # event count rolls over 255 -> 1 (3 events, 600 W)


def test_power_page_coasting_reads_zero():
    d = ant.PowerDecoder()
    d.feed(p10(1, 200, 200, cad=88), 0.0)
    assert d.feed(p10(1, 200, 200, cad=88), 1.0) == {}                    # same event, recently: no news
    assert d.feed(p10(1, 200, 200, cad=88), 2.5) == {"power": 0, "cadence": 0}  # stopped pedalling
    assert d.feed(p10(2, 400, 200, cad=85), 3.0) == {"power": 200, "cadence": 85}


def test_crank_torque_page_gives_cadence_when_page_10_has_none():
    d = ant.PowerDecoder()
    assert d.feed(p10(1, 0, 200, cad=0xFF), 0.0) == {"power": 200}
    d.feed(p12(1, 1, 0, 0), 0.1)
    # one crank revolution in 1365/2048 s = 90 rpm
    assert d.feed(p12(2, 2, 1365, 32 * 30), 0.8) == {"cadence": 90}
    assert d.feed(p10(2, 210, 210, cad=0xFF), 1.0) == {"power": 210}  # power stays with page 0x10


def test_crank_torque_page_alone_gives_power():
    d = ant.PowerDecoder()
    d.feed(p12(1, 1, 0, 0), 0.0)
    # 30 Nm per revolution, 90 rpm: 30 * 2 * pi * 1.5 = 283 W
    assert d.feed(p12(2, 2, 1365, 32 * 30), 0.7) == {"cadence": 90, "power": 283}


def test_calibration_answer():
    d = ant.PowerDecoder()
    assert d.feed(bytes([0x01, 0xAC, 0xFF, 0xFF, 0xFF, 0xFF, 0x2C, 0x01]), 0) == {"calibration": {"ok": True, "offset": 300}}
    assert d.feed(bytes([0x01, 0xAF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00, 0x00]), 0)["calibration"]["ok"] is False
    assert ant.calibration_request() == bytes([0x01, 0xAA, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])


# ---------- the radio against a fake stick ----------
@pytest.fixture
def stick():
    return FakeStick()


def test_radio_configures_channel_and_delivers_pages(stick):
    pm = stick.sensor(ant.POWER_TYPE, 4242)
    pm.page = p10(1, 0, 180)
    got, states = [], []
    radio = AntRadio(lambda k, p, t: got.append((k, p)), lambda k, s: states.append((k, s)),
                     transport=stick.factory(), key=KEY, backoff=0.01)
    radio.set("power", (ant.POWER_TYPE, 4242, 5))
    try:
        until(lambda: got, "a power page")
        assert got[0] == ("power", p10(1, 0, 180))
        assert stick.key == KEY and stick.ext
        assert stick.channels[1]["id"] == (11, 4242, 5)
        assert ("power", "connected") in states and radio.status()["state"] == "ok"
    finally:
        radio.stop()


def test_radio_scan_lists_sensors_by_device_number(stick):
    stick.sensor(ant.POWER_TYPE, 777).page = p10(1, 0, 0)
    stick.sensor(ant.HR_TYPE, 555).page = hrp(1, 120)
    radio = AntRadio(lambda *a: None, transport=stick.factory(), key=KEY, backoff=0.01)
    try:
        found = radio.scan("power", 0.5)
        assert [(d["number"], d["address"]) for d in found] == [(777, "ant:11:777:5")]
        until(lambda: radio.status()["state"] == "off", "stick released once nothing is wanted")
    finally:
        radio.stop()


def test_radio_reports_missing_stick_and_recovers_when_plugged_in(stick):
    stick.plugged = False
    pm = stick.sensor(ant.POWER_TYPE, 1)
    pm.page = p10(1, 0, 100)
    got = []
    radio = AntRadio(lambda k, p, t: got.append(p), transport=stick.factory(), key=KEY, backoff=0.01)
    radio.set("power", (11, 1, 5))
    try:
        until(lambda: radio.status()["state"] == "missing", "missing")
        assert "Plug it in" in radio.status()["error"]
        stick.plugged = True
        until(lambda: got, "data after plugging in", t=15)
        stick.plugged = False  # pulled mid-ride
        until(lambda: radio.status()["state"] == "missing", "missing again")
        n = len(got)
        stick.plugged = True
        until(lambda: len(got) > n, "data again", t=15)
        assert stick.opens >= 2
    finally:
        radio.stop()


def test_radio_busy_stick(stick):
    stick.busy = True
    radio = AntRadio(lambda *a: None, transport=stick.factory(), key=KEY, backoff=0.01)
    radio.set("hr", (120, 9, 1))
    try:
        until(lambda: radio.status()["state"] == "access", "access")
        assert "Garmin Express" in radio.status()["error"]
    finally:
        radio.stop()


# ---------- the hub ----------
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_hub(tmp_path, stick, settings=None, clock=None):
    h = DeviceHub(tmp_path / "devices.json", ble_enabled=False, ant_enabled=True, ant_transport=stick.factory(),
                  backoff=0.01, **({"clock": clock} if clock else {}))
    h.settings = lambda: settings or {}
    return h


def trainer_data(h, power=None, cadence=None, speed=30.0, hr=None):
    h.mode = "ble"
    vals = {"power": power, "cadence": cadence, "speed": speed, "hr": hr}
    h._update("trainer", {k: v for k, v in vals.items() if v is not None})


def test_hub_picks_power_meter_cadence_over_the_trainer(tmp_path):
    clk = Clock()
    h = DeviceHub(None, ble_enabled=False, ant_enabled=False, clock=clk)
    h._wanted["power"] = True
    trainer_data(h, power=200, cadence=70)
    assert (h.r.power, h.r.cadence) == (200, 70)       # trainer alone
    h._update("power", {"power": 190, "cadence": 92})
    assert (h.r.power, h.r.cadence) == (200, 92)       # auto: trainer power (ERG), power meter cadence
    assert h.used == {"power": "trainer", "cadence": "power", "hr": None}
    h.settings = lambda: {"src": {"power": "power", "cadence": "trainer"}}
    trainer_data(h, power=201, cadence=71)
    assert (h.r.power, h.r.cadence) == (190, 71)       # the rider's picks
    s = h.status()["sources"]
    assert s["pick"] == {"power": "power", "cadence": "trainer", "hr": "auto"}
    assert [x["id"] for x in s["list"]] == ["trainer", "power"]
    assert s["list"][1]["values"] == {"power": 190, "cadence": 92}


def test_hub_falls_back_when_the_picked_source_goes_quiet_and_returns(tmp_path):
    clk = Clock()
    h = DeviceHub(None, ble_enabled=False, ant_enabled=False, clock=clk)
    h._wanted["power"] = True
    h.settings = lambda: {"src": {"cadence": "power"}}
    trainer_data(h, power=200, cadence=70)
    h._update("power", {"power": 190, "cadence": 92})
    assert h.r.cadence == 92
    clk.t += 4                                         # the power meter stops sending
    trainer_data(h, power=200, cadence=71)
    assert h.r.cadence == 71 and h.used["cadence"] == "trainer"
    assert h.status()["sources"]["fallback"]["cadence"] is True
    h._update("power", {"power": 195, "cadence": 93})
    assert h.r.cadence == 93 and not h.status()["sources"]["fallback"]["cadence"]


def test_hub_refresh_hands_over_without_new_trainer_data():
    clk = Clock()
    h = DeviceHub(None, ble_enabled=False, ant_enabled=False, clock=clk)
    h._wanted["power"] = True
    h.mode = "ble"
    h._update("power", {"power": 190, "cadence": 92})
    assert (h.r.power, h.r.cadence) == (190, 92)       # no trainer data: the power meter fills both
    clk.t += 4
    h.refresh()
    assert (h.r.power, h.r.cadence) == (0, 0)          # nothing fresh: zero, as a stale trainer reads


def test_hub_hr_from_strap_then_trainer():
    clk = Clock()
    h = DeviceHub(None, ble_enabled=False, ant_enabled=False, clock=clk)
    h._wanted["hr"] = True
    h.hr = {"address": "ant:120:9:1", "name": "ANT+ heart rate 9", "transport": "ant"}
    trainer_data(h, power=150, hr=99)
    assert (h.r.hr, h.r.hr_src) == (99, "hub")
    h._update("hr", {"hr": 140})
    assert (h.r.hr, h.r.hr_src) == (140, "ANT+ heart rate 9")
    h.settings = lambda: {"src": {"hr": "trainer"}}
    trainer_data(h, power=150, hr=98)
    assert h.r.hr == 98


def test_hub_ant_power_meter_end_to_end(tmp_path, stick):
    pm = stick.sensor(ant.POWER_TYPE, 31337)
    h = make_hub(tmp_path, stick)
    h.start()
    try:
        found = h.scan("power", 0.4)
        pm.page = p10(1, 0, 0)
        found = found or h.scan("power", 0.4)
        assert found == [{"address": "ant:11:31337:5", "name": "ANT+ power meter 31337", "rssi": None, "transport": "ant",
                          "maker": None, "trainer_broadcast": False}]
        h.connect("power", found[0]["address"], found[0]["name"])
        assert json.loads((tmp_path / "devices.json").read_text())["power"]["transport"] == "ant"
        ev = [1, 0]

        def pedal(w, cad):
            ev[0] += 1
            ev[1] += w
            pm.send(p10(ev[0], ev[1], w, cad))
        pedal(220, 91)
        until(lambda: h.power_state == "connected", "power meter connected")
        until(lambda: h.r.cadence == 91, "cadence from the power meter")
        st = h.status()
        assert st["power_name"] == "ANT+ power meter 31337" and st["power_transport"] == "ant"
        assert st["ant"]["state"] == "ok"
        # calibration round trip
        pm.reply = bytes([0x01, 0xAC, 0xFF, 0xFF, 0xFF, 0xFF, 0x10, 0x00])
        h.calibrate()
        until(lambda: (h.calibration or {}).get("state") == "done", "calibration answer")
        assert h.calibration["offset"] == 16 and pm.acks == [ant.calibration_request()]
        # out of range: back to searching
        pm.on = False
        until(lambda: h.power_state == "connecting", "searching again")
        pm.on = True
        pedal(230, 92)
        until(lambda: h.power_state == "connected" and h.r.cadence == 92, "back")
        h.disconnect("power")
        until(lambda: h._radio.status()["state"] == "off", "stick released")
        assert json.loads((tmp_path / "devices.json").read_text())["power"] is None
    finally:
        h.stop()


def test_hub_remembers_ant_devices_across_restart(tmp_path, stick):
    (tmp_path / "devices.json").write_text(json.dumps({
        "power": {"address": "ant:11:5:5", "name": "P2M", "transport": "ant"},
        "hr": {"address": "ant:120:6:1", "name": "Strap", "transport": "ant"}}))
    stick.sensor(ant.POWER_TYPE, 5).page = p10(1, 0, 0, cad=0)
    stick.sensor(ant.HR_TYPE, 6, trans=1).page = hrp(1, 133)
    h = make_hub(tmp_path, stick)
    h.start()
    try:
        until(lambda: h.power_state == "connected" and h.hr_state == "connected", "both reconnect")
        until(lambda: h.r.hr == 133, "hr")
        assert h.r.hr_src == "Strap" and h.status()["hr_transport"] == "ant"
        assert h.source_name("power") == "P2M (ANT+)"
    finally:
        h.stop()


def test_connect_rejects_wrong_ant_address(tmp_path, stick):
    h = make_hub(tmp_path, stick)
    with pytest.raises(RuntimeError, match="not an ANT"):
        h.connect("power", "ant:120:5:1")
    with pytest.raises(RuntimeError, match="heart rate straps and power meters"):
        h.connect("trainer", "ant:17:5:1")


def test_ant_off_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("JUSTWATTS_ANT", "off")
    h = DeviceHub(tmp_path / "d.json", ble_enabled=False)
    assert h.ant_enabled is False
    with pytest.raises(RuntimeError, match="ANT"):
        h.connect("power", "ant:11:5:5")


# ---------- recording ----------
def test_ride_records_power_meter_cadence_and_names_the_sensors(tmp_path):
    from justwatts.engine import RideEngine
    clk = Clock()
    h = DeviceHub(None, ble_enabled=False, ant_enabled=False, clock=clk)
    h.trainer = {"address": "AA", "name": "Zwift Hub"}
    h.power = {"address": "ant:11:5:5", "name": "P2M", "transport": "ant"}
    h._wanted["power"] = True
    events = []
    eng = RideEngine(h, tmp_path, events.append, lambda: {"ftp": 200}, clock=clk, wall=lambda: 1_767_250_800 + clk.t)
    eng.control("load", {"workout": {"name": "ERG", "text": "5m 60%"}})
    eng.control("start", {})
    for i in range(30):
        clk.t += 1
        trainer_data(h, power=120, cadence=60)   # the trainer's own (rough) cadence estimate
        h._update("power", {"power": 118, "cadence": 88 + i % 3})
        eng.tick(1.0)
    cads = [x[3] for x in eng.ride.samples]
    pows = [x[2] for x in eng.ride.samples]
    assert cads and all(88 <= c <= 90 for c in cads), cads
    assert set(pows) == {120}  # power stays with the trainer (auto)
    assert eng.ride.sensors == {"power": ["Zwift Hub"], "cadence": ["P2M (ANT+)"]}
    assert any(e.startswith("SENSORS ") and "cadence P2M (ANT+)" in e for e in events)
    assert eng.ride.payload()["sensors"]["cadence"] == ["P2M (ANT+)"]


# ---------- justwatts ant-check ----------
def test_ant_check_cli_lists_sensors_and_shows_power(stick):
    from types import SimpleNamespace
    from justwatts.cli import cmd_ant_check
    pm = stick.sensor(ant.POWER_TYPE, 2024)
    pm.page = p10(1, 0, 150, cad=87)
    stick.sensor(ant.HR_TYPE, 77, trans=1).page = hrp(1, 128)
    lines = []
    import justwatts.antradio as ar
    real = ar.network_key
    ar.network_key = lambda: KEY
    try:
        args = SimpleNamespace(seconds=0.4, listen=0.6, verbose=False)
        assert cmd_ant_check(args, transport=stick.factory(), out=lines.append) == 0
    finally:
        ar.network_key = real
    text = "\n".join(lines)
    assert "found ant:11:2024:5" in text and "found ant:120:77:1" in text
    assert "cadence 87" in text


def test_ant_check_cli_without_a_stick(stick):
    from types import SimpleNamespace
    from justwatts.cli import cmd_ant_check
    stick.plugged = False
    lines = []
    import justwatts.antradio as ar
    real = ar.network_key
    ar.network_key = lambda: KEY
    try:
        assert cmd_ant_check(SimpleNamespace(seconds=2.5, listen=0, verbose=False), transport=stick.factory(), out=lines.append) == 1
    finally:
        ar.network_key = real
    assert any("No ANT+ stick found" in x for x in lines), lines


# ---------- the USB transport, with pyusb stood in for ----------
def test_usb_open_tries_each_backend_until_one_can_open_the_stick(monkeypatch):
    import usb.core
    import usb.util
    import justwatts.antradio as ar

    class Ep:
        def __init__(self, addr):
            self.bEndpointAddress = addr

    class Dev:
        def __init__(self, ok):
            self.ok = ok

        def is_kernel_driver_active(self, i):
            raise NotImplementedError

        def set_configuration(self):
            if not self.ok:
                raise usb.core.USBError("Operation not supported or unimplemented on this platform")

        def get_active_configuration(self):
            return {(0, 0): [Ep(0x01), Ep(0x81)]}

    devs = {"libusb1": Dev(False), "libusb0": Dev(True)}
    monkeypatch.setattr(ar, "_backends", lambda: ["libusb1", "libusb0"])
    monkeypatch.setattr(usb.core, "find", lambda idVendor, idProduct, backend: devs[backend] if idProduct == 0x1008 else None)
    monkeypatch.setattr(usb.util, "find_descriptor", lambda intf, custom_match: next(e for e in intf if custom_match(e)))
    monkeypatch.setattr(usb.util, "claim_interface", lambda dev, i: None)
    monkeypatch.setattr(usb.util, "dispose_resources", lambda dev: None)
    t = ar.UsbTransport()
    t.open()
    assert t.dev is devs["libusb0"] and t.name == "ANTUSB2" and t.ep_in.bEndpointAddress == 0x81

    devs["libusb0"] = Dev(False)
    with pytest.raises(ar.StickError) as e:
        ar.UsbTransport().open()
    assert e.value.state == "access" and "not supported" in str(e.value)

    monkeypatch.setattr(usb.core, "find", lambda **kw: None)
    with pytest.raises(ar.StickError) as e:
        ar.UsbTransport().open()
    assert e.value.state == "missing"


def test_a_radio_that_is_off_forgets_none_of_its_devices(tmp_path, stick):
    (tmp_path / "devices.json").write_text(json.dumps({"trainer": {"address": "AA", "name": "Hub"}, "power": None}))
    stick.sensor(ant.POWER_TYPE, 5).page = p10(1, 0, 0)
    h = make_hub(tmp_path, stick)  # Bluetooth off (like --no-ble), ANT+ on
    h.start()
    try:
        h.connect("power", "ant:11:5:5", "P2M")
        saved = json.loads((tmp_path / "devices.json").read_text())
        assert saved["trainer"] == {"address": "AA", "name": "Hub"} and saved["power"]["name"] == "P2M"
        assert h.status()["trainer"] == "none"  # remembered, not connected
        h.disconnect("trainer")                 # an explicit disconnect does forget it
        assert json.loads((tmp_path / "devices.json").read_text())["trainer"] is None
    finally:
        h.stop()


def test_scan_on_a_stick_without_extended_messages_asks_for_the_channel_id(stick):
    stick.ext_supported = False
    stick.sensor(ant.POWER_TYPE, 888).page = p10(1, 0, 0)
    radio = AntRadio(lambda *a: None, transport=stick.factory(), key=KEY, backoff=0.01)
    try:
        assert [d["address"] for d in radio.scan("power", 0.5)] == ["ant:11:888:5"]
        assert not stick.ext
    finally:
        radio.stop()
