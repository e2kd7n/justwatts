"""End to end through the HTTP server: a Bluetooth trainer in ERG, an ANT+ power meter on a fake stick,
the rider's source picks, and the saved ride and its FIT file carrying the power meter's cadence."""
import io
import json
import struct
import threading
import time

import pytest

from justwatts import ant, ftms
from justwatts import history as H
from justwatts.config import Config
from justwatts.devices import DeviceHub
from justwatts.server import make_server

from conftest import free_port, request
from fake_ant import FakeStick
from test_ftms_devices import FakeBle, ibd, until


@pytest.fixture
def rig(tmp_path):
    stick, ble = FakeStick(), FakeBle()
    port = free_port()
    cfg = Config(port=port, data=tmp_path / "data", garmin_tokens=tmp_path / "gt")
    hub = DeviceHub(cfg.data / "devices.json", ble_enabled=True, ble=ble, ant_enabled=True,
                    ant_transport=stick.factory(), backoff=0.01)
    hub._ant().key = [0] * 8
    server = make_server(cfg, quiet=True, ticker=False, devices=True, hub=hub)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}"
    page = {"Origin": url, "X-HW": "1"}

    def req(method, path, body=None):
        return request(port, method, path, body, headers=page)
    yield server, hub, stick, ble, req
    server.shutdown()
    server.server_close()
    hub.stop()


def p10(ev, acc, inst, cad):
    return bytes([0x10, ev & 0xFF, 0xFF, cad, acc & 0xFF, acc >> 8 & 0xFF, inst & 0xFF, inst >> 8])


def test_erg_on_bluetooth_trainer_with_ant_power_meter_cadence(rig):
    server, hub, stick, ble, req = rig
    pm = stick.sensor(ant.POWER_TYPE, 4321)
    pm.page = p10(0, 0, 0, 0)
    ble.advertise("AA", "Zwift Hub", [ftms.FTMS_SERVICE])

    # pair: the trainer over Bluetooth, the power meter over ANT+ (listed with its transport)
    st, j = req("POST", "/api/devices", {"action": "scan", "kind": "power", "timeout": 0.5})
    assert st == 200, j
    assert {"address": "ant:11:4321:5", "name": "ANT+ power meter 4321", "rssi": None, "transport": "ant",
            "maker": None, "trainer_broadcast": False} in j["devices"]
    st, j = req("POST", "/api/devices", {"action": "connect", "kind": "power", "address": "ant:11:4321:5",
                                         "name": "ANT+ power meter 4321"})
    assert st == 200 and j["power_transport"] == "ant"
    assert req("POST", "/api/devices", {"action": "connect", "kind": "trainer", "address": "AA", "name": "Zwift Hub"})[0] == 200
    until(lambda: hub.mode == "ble", "trainer connected")
    trainer = [c for c in ble.clients if c.is_connected and ftms.INDOOR_BIKE_DATA in c.notify][-1]

    # a bad pick is ignored, a good one kept
    st, j = req("POST", "/api/settings", {"src": {"cadence": "power", "power": "nonsense"}})
    assert j["settings"]["src"] == {"power": "auto", "cadence": "power", "hr": "auto"}

    eng = server.engine
    assert req("POST", "/api/ride/control", {"action": "load", "workout": {"name": "ERG 200", "text": "10m 200w"}})[0] == 200
    assert req("POST", "/api/ride/control", {"action": "start"})[0] == 200
    until(lambda: any(w[:1] == b"\x05" for w in trainer.writes), "ERG target sent to the trainer")

    ev = [0, 0]
    for i in range(40):
        ev[0] += 1
        ev[1] += 198
        pm.send(p10(ev[0], ev[1], 198, 90 + i % 2))
        # the trainer reports its own power and a rough cadence estimate
        trainer.notify[ftms.INDOOR_BIKE_DATA](None, bytearray(ibd(0x0044, struct.pack("<H", 3000), struct.pack("<H", 120),
                                                                   struct.pack("<h", 201))))
        until(lambda: hub.power_state == "connected" and hub.src["power"]["v"].get("cadence") == 90 + i % 2, "page in")
        eng.tick(1.0)

    st, state = req("GET", "/api/state")
    state = state["state"]
    srcs = state["devices"]["sources"]
    assert [x["id"] for x in srcs["list"]] == ["trainer", "power"]
    assert srcs["used"] == {"power": "trainer", "cadence": "power", "hr": None}
    assert state["live"]["cadence"] in (90, 91) and state["live"]["power"] == 201

    st, j = req("POST", "/api/ride/control", {"action": "end"})
    assert st == 200 and j["saved"], j
    saved = json.loads((server.cfg.rides / f"{j['id']}.json").read_text())
    cads = [x[3] for x in saved["samples"]]
    assert cads and set(cads) <= {90, 91}, cads              # the power meter's cadence, not the trainer's 60
    assert {x[2] for x in saved["samples"]} == {201}          # power from the trainer (auto)
    assert saved["sensors"] == {"power": ["Zwift Hub"], "cadence": ["ANT+ power meter 4321"]}

    fitdecode = pytest.importorskip("fitdecode")
    recs = []
    with fitdecode.FitReader(io.BytesIO(H.fit_encode(saved)), check_crc=fitdecode.CrcCheck.RAISE) as fr:
        for frame in fr:
            if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "record":
                recs.append(frame)
    assert recs and {r.get_value("cadence") for r in recs} <= {90, 91}


def test_devices_api_validates_power_and_calibrate(rig):
    server, hub, stick, ble, req = rig
    st, j = req("POST", "/api/devices", {"action": "calibrate", "kind": "power"})
    assert st == 503 and "ANT+ power meter" in j["error"]
    st, j = req("POST", "/api/devices", {"action": "connect", "kind": "power", "address": "ant:120:5:1"})
    assert st == 503 and "not an ANT+ power" in j["error"]
    st, j = req("POST", "/api/devices", {"action": "scan", "kind": "bogus"})
    assert st == 400


def test_scan_reports_a_missing_stick_but_still_lists_bluetooth(rig):
    server, hub, stick, ble, req = rig
    stick.plugged = False
    ble.advertise("CC", "Stages", [ftms.CPS_SERVICE])
    st, j = req("POST", "/api/devices", {"action": "scan", "kind": "power", "timeout": 2})
    assert st == 200
    assert [d["name"] for d in j["devices"]] == ["Stages"] and j["devices"][0]["transport"] == "ble"
    assert any("ANT+" in w and "No ANT+ stick" in w for w in j["warnings"]), j["warnings"]


def test_bluetooth_power_meter_cadence_from_crank_revolutions(rig):
    server, hub, stick, ble, req = rig
    ble.advertise("CC", "Stages", [ftms.CPS_SERVICE])
    assert req("POST", "/api/devices", {"action": "connect", "kind": "power", "address": "CC", "name": "Stages"})[0] == 200
    until(lambda: hub.power_state == "connected", "power meter connected")
    c = [c for c in ble.clients if ftms.CPS_MEASUREMENT in c.notify][-1]

    def cps(power, revs, t1024):
        return bytearray(struct.pack("<Hh", 0x20, power) + struct.pack("<HH", revs, t1024))
    c.notify[ftms.CPS_MEASUREMENT](None, cps(180, 10, 1000))
    c.notify[ftms.CPS_MEASUREMENT](None, cps(185, 11, 1000 + 683))   # one rev in 683/1024 s = 90 rpm
    assert (hub.r.power, hub.r.cadence) == (185, 90)
    c.notify[ftms.CPS_MEASUREMENT](None, cps(186, 11, 1683))         # same crank event: cadence holds
    assert hub.r.cadence == 90


def test_kickr_legacy_erg_workout_with_ant_cadence(rig):
    """The rider's own setup: a 2015 KICKR (Wahoo control, no FTMS) following an ERG workout, cadence from an ANT+
    power meter. The KICKR sends no crank data, so cadence must come from the power meter; when the power meter
    goes quiet, power carries on from the trainer."""
    from types import SimpleNamespace
    server, hub, stick, ble, req = rig
    orig = ble.BleakClient.__init__

    def init(self, address, *a, **kw):
        orig(self, address, *a, **kw)
        self.services = [SimpleNamespace(uuid=ftms.CPS_SERVICE, characteristics=[
            SimpleNamespace(uuid=u) for u in (ftms.CPS_MEASUREMENT, ftms.WAHOO_TRAINER)])]
    ble.BleakClient.__init__ = init
    pm = stick.sensor(ant.POWER_TYPE, 777)
    pm.page = p10(0, 0, 0, 0)
    ble.advertise("KK", "KICKR 2A1F", [ftms.CPS_SERVICE])

    st, j = req("POST", "/api/devices", {"action": "scan", "kind": "trainer", "timeout": 0.5})
    assert [(d["address"], d.get("note")) for d in j["devices"]] == [("KK", "Wahoo or power only")]
    assert req("POST", "/api/devices", {"action": "connect", "kind": "power", "address": "ant:11:777:5"})[0] == 200
    assert req("POST", "/api/devices", {"action": "connect", "kind": "trainer", "address": "KK", "name": "KICKR 2A1F"})[0] == 200
    until(lambda: hub.mode == "ble", "trainer connected")
    kickr = [c for c in ble.clients if c.is_connected and ftms.WAHOO_TRAINER in c.notify][-1]
    st, state = req("GET", "/api/state")
    assert state["state"]["devices"]["trainer_protocol"] == "wahoo"

    eng = server.engine
    assert req("POST", "/api/ride/control", {"action": "load", "workout": {"name": "two steps", "text": "1m 150w\n1m 250w"}})[0] == 200
    assert req("POST", "/api/ride/control", {"action": "start"})[0] == 200
    until(lambda: ftms.wahoo_erg(150) in kickr.writes, "first ERG target")

    def kickr_power(w, revs, t):
        kickr.notify[ftms.CPS_MEASUREMENT](None, bytearray(struct.pack("<Hh", 0x10, w) + struct.pack("<IH", revs, t)))
    ev = [0, 0]
    for i in range(90):
        if i < 75:  # the power meter goes quiet for the last 15 s
            ev[0] += 1
            ev[1] += 150
            pm.send(p10(ev[0], ev[1], 150, 88))
            until(lambda: hub.src["power"]["v"].get("cadence") == 88, "page in")
        kickr_power(155 if i < 60 else 245, 1000 + i * 4, (i * 2048) & 0xFFFF)
        if i == 75:
            pm.on = False                 # out of range: nothing more from it
        if i == 80:                       # and its last reading is old now
            for k in hub.src["power"]["t"]:
                hub.src["power"]["t"][k] -= 10
        eng.tick(1.0)
    until(lambda: ftms.wahoo_erg(250) in kickr.writes, "second ERG target")
    st, state = req("GET", "/api/state")
    live = state["state"]["live"]
    assert live["power"] == 245 and live["cadence"] == 0 and live["speed_kmh"] > 20

    st, j = req("POST", "/api/ride/control", {"action": "end"})
    assert st == 200 and j["saved"], j
    saved = json.loads((server.cfg.rides / f"{j['id']}.json").read_text())
    s = saved["samples"]
    assert {x[3] for x in s[5:70]} == {88}            # cadence from the power meter
    assert {x[2] for x in s[5:55]} == {155} and s[-1][2] == 245   # power from the KICKR
    assert s[-1][3] == 0                               # power meter quiet: no stale cadence
    assert saved["sensors"]["power"] == ["KICKR 2A1F"] and "cadence" in saved["sensors"]
