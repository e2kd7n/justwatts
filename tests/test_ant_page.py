"""The page's Sensors parts (power meter row, Settings > Sensors, the cadence tile) with the real app.js,
against a server with a fake Bluetooth trainer and an ANT+ power meter on a fake stick."""
import json
import struct
import subprocess
import threading
import time

from conftest import REPO
from justwatts import ant, ftms
from test_ant_server import p10, rig  # noqa: F401 - the server fixture
from test_app_smoke import FastTicker
from test_ftms_devices import until

SCRIPT = REPO / "tests" / "js" / "sensors_page.mjs"


def test_sensors_on_the_page(node, rig):  # noqa: F811
    server, hub, stick, ble, req = rig
    server.cfg.app = REPO / "app"
    pm = stick.sensor(ant.POWER_TYPE, 4321)
    ble.advertise("AA", "Zwift Hub", [ftms.FTMS_SERVICE])
    assert req("POST", "/api/devices", {"action": "connect", "kind": "power", "address": "ant:11:4321:5",
                                        "name": "ANT+ power meter 4321"})[0] == 200
    assert req("POST", "/api/devices", {"action": "connect", "kind": "trainer", "address": "AA", "name": "Zwift Hub"})[0] == 200
    until(lambda: hub.mode == "ble", "trainer connected")
    trainer = [c for c in ble.clients if c.is_connected and ftms.INDOOR_BIKE_DATA in c.notify][-1]

    stop = threading.Event()

    def feed():  # the trainer (rough cadence 60) and the power meter (90 rpm), until the rider picks the power meter
        ev = [0, 0]
        pm.send(bytes([0x52, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 154, 4 << 4 | 2]))  # battery low, 2.6 V
        while not stop.is_set():
            trainer.notify[ftms.INDOOR_BIKE_DATA](None, bytearray(
                struct.pack("<H", 0x0044) + struct.pack("<H", 3000) + struct.pack("<H", 120) + struct.pack("<h", 201)))
            if (server.settings.get("src") or {}).get("cadence") == "power":
                pm.on = False  # ...then it goes quiet (asleep, out of range)
            else:
                ev[0] += 1
                ev[1] += 200
                pm.send(p10(ev[0], ev[1], 200, 90))
            time.sleep(0.1)
    t = threading.Thread(target=feed, daemon=True)
    t.start()
    try:
        with FastTicker(server.engine, period=0.1):
            p = subprocess.run([node, str(SCRIPT), str(server.cfg.port)], capture_output=True, text=True, timeout=90, encoding="utf-8")
    finally:
        stop.set()
        t.join()
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    f = out["first"]
    assert f["pmTxt"] == "ANT+ power meter 4321" and 'aria-label="ANT+: connected"' in f["pmDot"] and "Cadence: 90 rpm (recorded from this device)" in f["pmMeta"] and f["btnPM"] == "Options" and "(ANT+)" in f["pmTitle"]
    assert "ANT+ power meter 4321" in f["table"] and "Zwift Hub" in f["table"]
    assert '<td class="use">90 rpm</td>' in f["table"]            # cadence: the power meter's, ticked
    assert '<td class="use">201 W</td>' in f["table"]             # power: the trainer's (auto)
    assert f["pick"] == "auto" and f["lCs"].startswith("target ") and f["lC"] == 90
    assert f["ant"].startswith("In use")
    assert 'aria-label="Bluetooth: connected"' in f["tDot"] and 'aria-label="Trainer control (recorded from this device)"' in f["tMeta"]
    assert 'aria-label="Power: 201 W (recorded from this device)"' in f["tMeta"] and 'aria-label="Cadence: 60 rpm"' in f["tMeta"]
    fb = out["fallback"]
    assert fb["lC"] == 60 and fb["lCs"] == "from trainer: power meter quiet"
    assert '<td class="use">60 rpm</td>' in fb["table"] and "connecting" in fb["table"]
    off, on = out["dbgOff"], out["dbgOn"]
    assert off["val"] == "0" and "never uploaded" in off["txt"] and off["open"] == "none"
    assert off["tTitle"] == "Controlled over FTMS"
    assert on["val"] == "1" and str(server.cfg.debug_dir) in on["txt"] and on["open"] == "none"  # a browser: no folder button
    assert out["opened"] is True and server.settings["debugDevices"] is True and hub.trace is not None
    o, pn = out["opts"], out["panel"]
    assert o == {"btnPM": "Options", "btnTrainer": "Options", "btnHR": "Connect"}  # a connected source: options, not "Disconnect"
    assert pn["title"] == "ANT+ power meter 4321" and pn["sub"].startswith("ANT+ · ")
    # the power meter went quiet in step 2 (cadence from the trainer now): the panel says so
    assert "Cadence: quiet" in pn["body"] and "Recording from Zwift Hub" in pn["body"], pn["body"]
    assert "This device sends no heart rate" in pn["body"] and "Calibrate" in pn["body"]
    assert out["closed"] is True
    # battery: in the panel only, with what to do about it
    assert "Battery" in pn["body"] and "2.60 V · low" in pn["body"] and "Replace the battery soon." in pn["body"]
    assert "Battery" not in f["pmMeta"]
    assert "Spin-down" in out["tpanel"] and "Warm up for 10 minutes" in out["tpanel"] and 'id="sensSpin"' in out["tpanel"]
