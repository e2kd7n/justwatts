"""Device debug log (serve --debug-devices): every byte to and from the devices, in a local file only."""
import json
import struct
import threading

import pytest

from justwatts import ant, ftms
from justwatts import history as H
from justwatts.config import Config
from justwatts.devices import DeviceHub
from justwatts.devlog import DeviceTrace, enabled_by_env
from justwatts.server import make_server

from conftest import free_port, request
from fake_ant import FakeStick
from test_ftms_devices import FakeBle, until
from test_legacy_trainers import CPS_M, WAHOO, client, services


def lines(folder):
    return "".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob("devices-*.log")))


def test_trace_lines_rotation_and_keep(tmp_path):
    t = DeviceTrace(tmp_path / "debug", max_bytes=200, keep=2, clock=lambda: 12.5)
    t.write("IN", "trainer:AA", "2a63", b"\x10\x00\xd2\x00")
    t.note("trainer connected")
    s = lines(tmp_path / "debug")
    assert " 12.500 IN  trainer:AA 2a63 1000d200\n" in s and " 12.500 --- trainer connected\n" in s
    for i in range(30):
        t.write("OUT", "x", "y", bytes(20))
    t.close()
    assert len(list((tmp_path / "debug").glob("devices-*.log"))) == 2   # rotated, only the newest kept


def test_off_unless_asked(tmp_path, monkeypatch):
    monkeypatch.delenv("JUSTWATTS_DEBUG", raising=False)
    assert not enabled_by_env() and not Config(data=tmp_path).debug_enabled
    monkeypatch.setenv("JUSTWATTS_DEBUG", "devices")
    assert Config(data=tmp_path).debug_enabled
    assert not Config(data=tmp_path, debug_devices=False).debug_enabled
    h = DeviceHub(tmp_path / "d.json", ble_enabled=False, ant_enabled=False)
    assert h.trace is None and h.status()["debug_log"] is None


def test_kickr_bytes_both_ways(tmp_path):
    ble = FakeBle()
    orig = ble.BleakClient.__init__

    def init(self, address, *a, **kw):
        orig(self, address, *a, **kw)
        self.services = services((ftms.CPS_SERVICE, [CPS_M, WAHOO]))
    ble.BleakClient.__init__ = init
    tr = DeviceTrace(tmp_path / "debug")
    h = DeviceHub(tmp_path / "d.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01, trace=tr)
    h.start()
    try:
        assert h.status()["debug_log"] == str(tmp_path / "debug")
        ble.advertise("KK", "KICKR 1", [ftms.CPS_SERVICE])
        h.scan("trainer", 0.1)
        h.want({"k": "erg", "w": 150})
        h.connect("trainer", "KK", "KICKR 1")
        until(lambda: h.mode == "ble", "connected")
        c = client(ble, "KK")
        until(lambda: ftms.wahoo_erg(150) in c.writes, "ERG")
        c.notify[CPS_M](None, bytearray(struct.pack("<Hh", 0x10, 222) + struct.pack("<IH", 500, 0)))
        c.notify[WAHOO](None, bytearray(b"\x01\x42"))
        s = lines(tmp_path / "debug")
        assert "OUT trainer:KK a026e005 429600" in s                       # the ERG target written
        assert "IN  trainer:KK 2a63 1000de00f401000000" in s               # power from the KICKR
        assert "IN  trainer:KK a026e005 0142" in s                         # its answer
        assert "--- trainer connected: KICKR 1 (Wahoo control)" in s       # the hub's own messages, in order
        assert "--- scan trainer: KK 'KICKR 1'" in s
    finally:
        h.stop()


def test_ant_frames_both_ways(tmp_path):
    stick = FakeStick()
    pm = stick.sensor(ant.POWER_TYPE, 4321)
    pm.page = bytes([0x10, 1, 0xFF, 90, 200, 0, 200, 0])
    tr = DeviceTrace(tmp_path / "debug")
    h = DeviceHub(tmp_path / "d.json", ble_enabled=False, ant_enabled=True, ant_transport=stick.factory(),
                  backoff=0.01, trace=tr)
    h._ant().key = [0] * 8
    h.start()
    try:
        h.connect("power", "ant:11:4321:5", "PM")
        until(lambda: h.r.cadence == 90, "power meter page")
        s = lines(tmp_path / "debug")
        assert "OUT ant stick a4" in s                    # channel setup sent to the stick
        assert any(ln.split()[2:5] == ["IN", "ant", "stick"] and ln.split()[5][4:10] == "4e0110"
                   for ln in s.splitlines()), "a power page broadcast on channel 1"
    finally:
        h.stop()


def test_debug_log_never_leaves_the_data_dir(tmp_path):
    """Nothing in the debug log reaches a saved ride, the event log, a FIT upload or anything the server serves."""
    ble = FakeBle()
    tr = DeviceTrace(tmp_path / "data" / "debug")
    port = free_port()
    cfg = Config(port=port, data=tmp_path / "data", garmin_tokens=tmp_path / "gt", debug_devices=True)
    hub = DeviceHub(cfg.data / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01, trace=tr)
    server = make_server(cfg, quiet=True, ticker=False, devices=True, hub=hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = {"Origin": f"http://127.0.0.1:{port}", "X-HW": "1"}
    try:
        ble.advertise("AA", "Hub", [ftms.FTMS_SERVICE])
        assert request(port, "POST", "/api/devices", {"action": "connect", "kind": "trainer", "address": "AA"},
                       headers=page)[0] == 200
        until(lambda: hub.mode == "ble", "connected")
        c = [c for c in ble.clients if c.is_connected][-1]
        eng = server.engine
        request(port, "POST", "/api/ride/control", {"action": "load", "workout": {"name": "w", "text": "5m 150w"}},
                headers=page)
        request(port, "POST", "/api/ride/control", {"action": "start"}, headers=page)
        marker = bytes([0x44, 0x00, 0x34, 0x12, 0x5A, 0x00, 0xC8, 0x00])   # an Indoor Bike Data frame
        for _ in range(12):
            c.notify[ftms.INDOOR_BIKE_DATA](None, bytearray(marker))
            eng.tick(1.0)
        st, j = request(port, "POST", "/api/ride/control", {"action": "end"}, headers=page)
        assert j["saved"]
        log = lines(cfg.debug_dir)
        assert marker.hex() in log and log.count("\n") > 5

        ride_json = (cfg.rides / f"{j['id']}.json").read_text()
        events = json.dumps(request(port, "GET", "/api/events?n=2000", headers=page)[1])
        fit = H.fit_encode(json.loads(ride_json))
        for blob in (ride_json, events, (cfg.live_dir / "events.log").read_text(), fit.hex()):
            assert marker.hex() not in blob
        assert "debug" not in ride_json.lower()
        name = next(cfg.debug_dir.glob("devices-*.log")).name
        for path in (f"/debug/{name}", f"/../debug/{name}", f"/data/debug/{name}", f"/%2e%2e/debug/{name}"):
            st, _ = request(port, "GET", path, headers=page)
            assert st == 404, path
    finally:
        server.shutdown()
        server.server_close()
        hub.stop()


def test_serve_flag(monkeypatch, tmp_path):
    from justwatts import cli
    seen = {}
    monkeypatch.setattr("justwatts.server.serve", lambda cfg: seen.setdefault("cfg", cfg))
    cli.main(["serve", "--data", str(tmp_path), "--no-garmin", "--no-ble", "--debug-devices"])
    assert seen["cfg"].debug_enabled and seen["cfg"].debug_dir == tmp_path / "debug"


def _server(tmp_path, **cfg_kw):
    ble = FakeBle()
    port = free_port()
    cfg = Config(port=port, data=tmp_path / "data", garmin_tokens=tmp_path / "gt", **cfg_kw)
    hub = DeviceHub(cfg.data / "devices.json", ble_enabled=True, ble=ble, ant_enabled=False, backoff=0.01)
    server = make_server(cfg, quiet=True, ticker=False, devices=True, hub=hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    page = {"Origin": f"http://127.0.0.1:{port}", "X-HW": "1"}
    return server, hub, ble, lambda m, p, b=None: request(port, m, p, b, headers=page)


def test_settings_switch_turns_it_on_and_off(tmp_path):
    server, hub, ble, req = _server(tmp_path, debug_devices=None)
    try:
        assert hub.trace is None and req("GET", "/api/state")[1]["state"]["devices"]["debug_log"] is None
        st, j = req("POST", "/api/settings", {"debugDevices": True})
        assert j["settings"]["debugDevices"] is True and hub.trace is not None
        d = req("GET", "/api/state")[1]["state"]["devices"]
        assert d["debug_log"] == str(server.cfg.debug_dir) and d["debug_forced"] is False
        # devices connected before or after the switch are both logged (the client checks at each message)
        ble.advertise("AA", "Hub", [ftms.FTMS_SERVICE])
        req("POST", "/api/devices", {"action": "connect", "kind": "trainer", "address": "AA"})
        until(lambda: hub.mode == "ble", "connected")
        c = [c for c in ble.clients if c.is_connected][-1]
        c.notify[ftms.INDOOR_BIKE_DATA](None, bytearray(b"\x44\x00\x11\x22\x33\x00\x44\x00"))
        assert "IN  trainer:AA 2ad2 4400112233004400" in lines(server.cfg.debug_dir)
        assert req("POST", "/api/settings", {"debugDevices": "yes"})[1]["settings"]["debugDevices"] is True  # not a bool
        req("POST", "/api/settings", {"debugDevices": False})
        assert hub.trace is None
        before = lines(server.cfg.debug_dir)
        c.notify[ftms.INDOOR_BIKE_DATA](None, bytearray(b"\x44\x00\x99\x99\x33\x00\x44\x00"))
        assert lines(server.cfg.debug_dir) == before and "device debug log off" in before
        # a restart keeps the choice
        req("POST", "/api/settings", {"debugDevices": True})
    finally:
        server.shutdown()
        server.server_close()
        hub.stop()
    server2, hub2, _b, _r = _server(tmp_path, debug_devices=None)
    try:
        assert hub2.trace is not None
    finally:
        server2.shutdown()
        server2.server_close()
        hub2.stop()


def test_command_line_flag_cannot_be_switched_off_from_the_page(tmp_path):
    server, hub, ble, req = _server(tmp_path, debug_devices=True)
    try:
        assert hub.trace is not None and hub.trace_forced
        req("POST", "/api/settings", {"debugDevices": False})
        assert hub.trace is not None
        assert req("GET", "/api/state")[1]["state"]["devices"]["debug_forced"] is True
    finally:
        server.shutdown()
        server.server_close()
        hub.stop()
