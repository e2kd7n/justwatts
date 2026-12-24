"""ERG on a real trainer: lets go when cadence sags (no clamp "doom loop"), eases back in, sends targets
ahead by the trainer's settle time, and learns that settle time. The simulated trainer is untouched."""
import json
from types import SimpleNamespace

import pytest

from justwatts.engine import RideEngine


class Hub:
    def __init__(self):
        self.mode, self.trainer, self.sent, self.gear = "ble", {"address": "KK"}, [], 12
        self.r = SimpleNamespace(power=0.0, cadence=0.0, speed=30.0, hr=0, hr_last=0.0, last=0.0)

    def want(self, cmd):
        self.sent.append(dict(cmd))

    def set_gear(self, g):
        self.gear = g

    def status(self):
        return {}


class Rig:
    def __init__(self, tmp_path, settings=None):
        self.t = 1000.0
        self.hub = Hub()
        self.settings = {"ftp": 200, **(settings or {})}
        self.events = []
        self.e = RideEngine(self.hub, tmp_path, self.events.append, lambda: self.settings, clock=lambda: self.t,
                            wall=lambda: 1.7e9 + self.t)

    def ride(self, text):
        self.e.control("load", {"workout": {"name": "T", "text": text}})
        self.e.control("start", {})

    def tick(self, n=1, power=None, cadence=90.0):
        for _ in range(n):
            self.t += 1
            d = self.hub.r
            last = self.hub.sent[-1] if self.hub.sent else {}
            d.power = power if power is not None else (last.get("w") or 0)
            d.cadence, d.last = cadence, self.t
            self.e.tick(1.0)
        return self.hub.sent[-1]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path, {"ergLead": 0})


def test_low_cadence_lets_go_and_eases_back_in(rig):
    rig.ride("20m 100%")
    assert rig.tick(5) == {"k": "erg", "w": 200}
    rig.tick(1, cadence=50)
    assert rig.hub.sent[-1]["k"] == "erg"  # one second low: still holding
    assert rig.tick(1, cadence=50) == {"k": "res", "r": RideEngine.ERG_LIGHT}  # two: let go
    assert rig.e.state({})["ride"]["erg_released"] and "spin up" in (rig.e.notice or "").lower()
    assert any("ERG RELEASED" in x for x in rig.events)
    rig.tick(1, cadence=65, power=120)
    assert rig.hub.sent[-1]["k"] == "res"  # under 70: not yet
    first = rig.tick(1, cadence=75, power=120)
    assert first["k"] == "erg" and 120 <= first["w"] < 200  # one second over 70: eased in from the rider's power
    ws = [rig.tick(1, power=150)["w"] for _ in range(4)]
    assert ws == sorted(ws) and ws[-1] == 200 and not rig.e.state({})["ride"]["erg_released"]


def test_already_at_the_target_takes_it_straight_back(rig):
    rig.ride("20m 100%")
    rig.tick(5)
    rig.tick(2, cadence=50)
    assert rig.tick(1, cadence=80, power=260) == {"k": "erg", "w": 200}  # no easing in from above


def test_spinning_up_from_a_start_is_not_grinding(rig):
    """Seen on a real ride: 12-36 rpm while getting going from a stop released ERG before the rider was up to
    speed. Slow cadence counts only once cadence has reached the take-back cadence since starting or resuming."""
    rig.ride("20m 100%")
    assert rig.tick(8, cadence=30, power=120) == {"k": "erg", "w": 200}
    assert not rig.e.state({})["ride"]["erg_released"]
    rig.tick(2, cadence=80)
    assert rig.tick(2, cadence=50)["k"] == "res"  # up to speed once: now slow pedalling lets go


def test_no_release_without_a_cadence_source_or_when_switched_off(tmp_path):
    r = Rig(tmp_path, {"ergLead": 0})
    r.ride("20m 100%")
    assert r.tick(10, cadence=0, power=200) == {"k": "erg", "w": 200}  # no cadence sensor: cadence 0 means unknown
    off = Rig(tmp_path / "b", {"ergLead": 0, "ergRelease": False})
    off.ride("20m 100%")
    off.tick(3)
    assert off.tick(6, cadence=40) == {"k": "erg", "w": 200}


def test_pause_asks_a_light_load_and_resume_eases_in(rig):
    rig.ride("20m 100%")
    rig.tick(5)
    rig.e.control("pause", {})
    assert rig.tick(1) == {"k": "res", "r": RideEngine.ERG_LIGHT}
    rig.e.control("pause", {})  # resume
    w = rig.tick(1, power=0)["w"]
    assert w < 200
    assert rig.tick(6)["w"] == 200


def test_targets_go_out_ahead_by_the_lead(tmp_path):
    r = Rig(tmp_path, {"ergLead": 4})
    r.ride("1m 50%, 1m 100%")
    r.tick(50)
    assert r.hub.sent[-1]["w"] == 100
    r.tick(6)  # el 56 + 4 s lead reaches the next step
    assert r.hub.sent[-1]["w"] == 200
    assert r.e.state({})["ride"]["target_w"] == 100  # the recorded target is still the plan's, at ride time
    assert r.e.ride.samples[-1][6] == 100


def test_the_lead_is_learned_per_trainer_and_kept(tmp_path):
    r = Rig(tmp_path, {"ergLead": "auto"})
    assert r.e.erg_lead() == RideEngine.LEAD_DEFAULT
    r.ride("2m 50%, 2m 100%, 2m 50%")
    r.tick(30, power=100)
    r.e.control("skip", {})  # a new target: 200 W
    for _ in range(5):  # the trainer takes ~4 s to get there
        r.tick(1, power=120)
    r.tick(3, power=200)
    assert 4 <= r.e.erg_lead() <= 6
    kept = json.loads((tmp_path / "erg_lead.json").read_text())
    assert "KK" in kept
    again = Rig(tmp_path, {"ergLead": "auto"})
    assert again.e.erg_lead() == pytest.approx(kept["KK"])
    again.hub.mode = "sim"
    assert again.e.erg_lead() == 0.0  # the simulated trainer needs none


def test_erg_settings_are_checked(tmp_path):
    from conftest import free_port
    from justwatts.config import Config
    from justwatts.server import make_server
    srv = make_server(Config(port=free_port(), data=tmp_path / "d"), quiet=True, ticker=False, devices=False)
    try:
        s = srv.update_settings({"ergRelease": False, "ergReleaseRpm": "50", "ergResumeRpm": 72, "ergLead": "4.5"})
        got = s.get("settings", s)
        assert (got["ergRelease"], got["ergReleaseRpm"], got["ergResumeRpm"], got["ergLead"]) == (False, 50, 72, 4.5)
        got = srv.update_settings({"ergRelease": "yes", "ergReleaseRpm": 5, "ergLead": 9})
        got = got.get("settings", got)
        assert (got["ergRelease"], got["ergReleaseRpm"], got["ergLead"]) == (False, 50, 4.5)  # bad values ignored
        assert srv.update_settings({"ergLead": "auto"}).get("settings", {}).get("ergLead", srv.settings["ergLead"]) == "auto"
    finally:
        srv.server_close()


def test_a_cadence_dropout_is_not_grinding(rig):
    """Seen on a real ride: the cadence source read 0 rpm for minutes while the rider held 190 W. That is a
    sensor gap, not low cadence: ERG keeps holding (stopping altogether pauses the ride instead)."""
    rig.ride("20m 100%")
    rig.tick(5)
    assert rig.tick(10, cadence=0, power=200) == {"k": "erg", "w": 200}
    assert not rig.e.state({})["ride"]["erg_released"]


def _match_rig(tmp_path, on=True, meter=1.05):
    """A trainer that holds exactly what it is sent, and a power meter that reads `meter` times the trainer."""
    r = Rig(tmp_path, {"ergLead": 0, "ergMatch": on})
    r.hub.src = {"trainer": {"v": {}, "t": {}}, "power": {"v": {}, "t": {}}}

    def step(n=1):
        for _ in range(n):
            r.t += 1
            held = (r.hub.sent[-1].get("w") if r.hub.sent else 0) or 0
            r.hub.src["trainer"]["v"]["power"], r.hub.src["trainer"]["t"]["power"] = held, r.t
            r.hub.src["power"]["v"]["power"], r.hub.src["power"]["t"]["power"] = held * meter, r.t
            d = r.hub.r
            d.power, d.cadence, d.last = held * meter, 90, r.t
            r.e.tick(1.0)
        return r.hub.sent[-1]
    return r, step


def test_power_match_holds_the_power_meters_watts(tmp_path):
    """Seen on a real ride: the KICKR held 190 W by its own measure while the power2max read ~5 % more. With
    power match on, the target sent to the trainer is corrected until the power meter reads the plan."""
    r, step = _match_rig(tmp_path)
    r.ride("10m 100%, 10m 120%")
    assert step(5) == {"k": "erg", "w": 200}  # the first seconds: the trainer settles before anything is measured
    sent = step(20)["w"]
    assert sent == round(200 / 1.05)  # one 10 s window after settling: corrected in one go
    assert abs(r.hub.src["power"]["v"]["power"] - 200) <= 1  # the power meter now reads the plan
    assert r.e.state({})["ride"]["erg_match"] == pytest.approx(1 / 1.05, abs=0.001)
    r.e.control("skip", {})  # a new target keeps the correction from the start
    assert step(1)["w"] == round(240 / 1.05)


def test_power_match_off_or_without_a_power_meter_sends_the_plan(tmp_path):
    r, step = _match_rig(tmp_path, on=False)
    r.ride("20m 100%")
    assert step(30) == {"k": "erg", "w": 200} and r.e.state({})["ride"]["erg_match"] is None
    r2, step2 = _match_rig(tmp_path / "b")
    r2.ride("20m 100%")
    step2(30)
    r2.hub.src["power"]["t"].clear()  # the power meter went quiet: the plan's own watts again
    r2.t += 1
    r2.e.tick(1.0)
    assert r2.hub.sent[-1] == {"k": "erg", "w": 200}


def test_power_match_stays_within_bounds(tmp_path):
    r, step = _match_rig(tmp_path, meter=1.5)  # a meter far off (wrong one paired?): limited to 15 %
    r.ride("20m 100%")
    assert step(25)["w"] == round(200 * RideEngine.MATCH_RANGE[0])


def test_recorded_power_as_measured_or_averaged(tmp_path):
    """Display smoothing is the page's; recordPower decides what goes in the ride file: as measured by default."""
    for win, want in ((0, 300), (3, 200), (5, 160)):
        r = Rig(tmp_path / str(win), {"recordPower": win})
        r.ride("20m 100%")
        for p in (100, 100, 100, 200, 300):
            r.tick(1, power=p)
        assert r.e.ride.samples[-1][2] == want, win
