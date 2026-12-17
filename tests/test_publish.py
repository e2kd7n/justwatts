"""Publishing: ride kind, name, matching, and find-then-update on Strava and intervals.icu (never a blind upload)."""
import json

import pytest

from justwatts import publish as P
from justwatts.integrations.base import IntegrationError, Resp, RideMeta, TEMPORARY
from justwatts.integrations.intervals import IntervalsConnector
from justwatts.integrations.strava_conn import StravaConnector

T0 = 1_766_000_000_000  # ms


def ride(name="Sweet Spot 3x8", watts=230, n=1800, ftp=250, course=None):
    s = [[T0 + i * 1000, i, watts, 90, 140, 30, 0] for i in range(n)]
    r = {"id": "r1", "name": name, "ftp": ftp, "samples": s, "start": T0}
    if course:
        r["course"] = course
    return r


def test_kind_workouts_indoor_courses_virtual():
    assert P.kind(ride()) == P.INDOOR
    assert P.kind(ride(course={"name": "Hawk Hill"})) == P.VIRTUAL
    assert P.STRAVA_TYPE[P.INDOOR] == {"sport_type": "Ride", "trainer": True}
    assert P.STRAVA_TYPE[P.VIRTUAL]["sport_type"] == "VirtualRide"


@pytest.mark.parametrize("watts,cat", [(120, "Recovery"), (170, "Endurance"), (200, "Tempo"), (230, "Sweet Spot"),
                                       (255, "Threshold"), (280, "VO2max"), (400, "Anaerobic")])
def test_category_from_power(watts, cat):
    assert P.category(ride(watts=watts)) == cat


def test_name_uses_workout_then_falls_back():
    assert P.name(ride()) == "Sweet Spot 3x8"
    assert P.name(ride(name="Just ride", watts=170, n=3900)) == "Endurance 1h05"
    assert P.name(ride(), "{workout} · {category}") == "Sweet Spot 3x8 · Sweet Spot"
    assert P.name(ride(), "{nope}") == "Sweet Spot 3x8"


def test_matching():
    assert P.parse_time_ms("2026-12-17 07:00:00") == P.parse_time_ms("2026-12-17T07:00:00Z")
    assert P.matches(T0, 1800, T0 + 60_000, 1790)
    assert not P.matches(T0, 1800, T0 + 300_000, 1800)  # started 5 min apart
    assert not P.matches(T0, 1800, T0, 600)            # a different, shorter ride
    cands = [("far", T0 + 110_000, 1800), ("near", T0 + 5_000, 1800), ("short", T0, 300)]
    assert P.best_match(T0, 1800, cands) == "near"
    assert P.best_match(None, 1800, cands) is None


class FakeStrava:
    def __init__(self, found=None):
        self.found, self.updates, self.uploads = found, [], []

    def find_activity(self, start_ms, duration_s=None):
        return self.found

    def update_activity(self, aid, name, sport_type, trainer, description=None):
        self.updates.append((aid, name, sport_type, trainer, description))
        return {"ok": True}

    def upload(self, fit, name, description, external_id, sport_type="Ride"):
        self.uploads.append((name, sport_type))
        return {"ok": True, "activity_id": 9}


def meta(**extra):
    return RideMeta("r1", "Sweet Spot 3x8", "summary", T0, "r1.fit", {"duration_s": 1800, "kind": "indoor", **extra})


def test_strava_updates_the_copy_garmin_forwarded():
    link = FakeStrava(found=321)
    out = StravaConnector(link).upload(b"fit", meta(forwarded=["strava"]))
    assert out["activity_id"] == 321 and out["adopted"]
    assert link.uploads == [] and link.updates == [(321, "Sweet Spot 3x8", "Ride", True, "summary")]


def test_strava_waits_for_garmins_copy_instead_of_uploading():
    link = FakeStrava()
    with pytest.raises(IntegrationError) as e:
        StravaConnector(link).upload(b"fit", meta(forwarded=["strava"]))
    assert e.value.kind == TEMPORARY and link.uploads == []


def test_strava_uploads_when_nothing_matches_and_garmin_does_not_forward():
    link = FakeStrava()
    StravaConnector(link).upload(b"fit", meta(kind="virtual"))
    assert link.uploads == [("Sweet Spot 3x8", "VirtualRide")]


class Routes:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, url, data=None, headers=None, timeout=30):
        self.calls.append((method, url, data))
        for m, sub, obj in self.routes:
            if m == method and sub in url:
                return Resp(200, {"content-type": "application/json"}, json.dumps(obj).encode())
        return Resp(404, {}, b"{}")


def test_intervals_renames_the_forwarded_copy(tmp_path):
    acts = [{"id": "i77", "start_date": "2025-12-17T19:33:30Z", "elapsed_time": 1795}]
    h = Routes([("GET", "/activities?", acts), ("PUT", "/activity/i77", {})])
    c = IntervalsConnector(tmp_path, http=h)
    c.file.write({"athlete_id": "i1", "api_key": "k" * 20})
    start = P.parse_time_ms("2025-12-17T19:33:20Z")
    out = c.upload(b"fit", RideMeta("r1", "Sweet Spot 3x8", "", start, "r1.fit", {"duration_s": 1800, "kind": "indoor"}))
    assert out["activity_id"] == "i77" and out["adopted"]
    put = next(x for x in h.calls if x[0] == "PUT")
    assert json.loads(put[2]) == {"name": "Sweet Spot 3x8", "type": "Ride", "trainer": True}
    assert not any(x[0] == "POST" for x in h.calls)


class FakeConn:
    def __init__(self, cid, results):
        self.id, self.results, self.calls = cid, list(results), 0

    def status(self):
        return {"connected": True}

    def upload(self, fit, meta):
        self.calls += 1
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


def test_publish_command_garmin_first_then_updates_forwarded_copy(tmp_path):
    from justwatts.config import Config
    cfg = Config()
    cfg.data = tmp_path
    cfg.rides.mkdir(parents=True)
    (cfg.rides / "r1.json").write_text(json.dumps(ride()))
    (tmp_path / "integrations").mkdir()
    (tmp_path / "integrations" / "state.json").write_text(json.dumps({"garmin": {"syncs_to": ["strava"]}}))
    garmin = FakeConn("garmin", [{"activity_id": 42, "url": "g/42"}])
    strava = FakeConn("strava", [IntegrationError(TEMPORARY, "waiting for Garmin's copy"),
                                 {"activity_id": 7, "adopted": True, "duplicate": True}])
    lines, naps = [], []
    code = P.run(cfg, None, ["garmin", "strava"], out=lines.append, sleep=naps.append,
                 conns={"garmin": garmin, "strava": strava, "intervals": FakeConn("intervals", [{}])})
    assert code == 0 and naps == [P.WAIT_S] and strava.calls == 2
    assert lines[0].startswith('r1: "Sweet Spot 3x8" (indoor') and "strava: updated 7" in lines[-1]
    meta = json.loads((cfg.rides / "meta" / "r1.json").read_text())
    assert meta["garmin"] == 42 and meta["strava"] == 7


def test_only_descriptions_we_wrote_are_replaced():
    from justwatts.strava import CREDIT, ours
    assert ours("NP 200 W | ...\nRecorded with Just Watts") and ours(f"NP 1\n{CREDIT}\n")
    assert not ours("Legs felt great") and not ours("")


def test_publishing_settings_are_validated(srv):
    s = srv.server.update_settings({"publishName": "x" * 200, "creditLine": "yes", "publishStats": False})["settings"]
    assert s["publishName"] == "{workout}" and s["creditLine"] is True and s["publishStats"] is False
    assert srv.server.update_settings({"publishName": "{category} {duration}"})["settings"]["publishName"] == "{category} {duration}"


def test_js_twin_agrees(node):
    from conftest import REPO, run_node
    cases = [(ride(watts=w), t) for w in (120, 170, 200, 230, 255, 280, 400) for t in ("{workout}", "{workout} · {category}")]
    cases += [(ride(name="Just ride", watts=170, n=3900), "{workout}"), (ride(course={"name": "Hawk Hill"}), "{kind}: {workout}"),
              (ride(), "{nope}"), (ride(n=100), "{workout}")]
    js = run_node(node, REPO / "tests" / "js" / "publish_bridge.mjs", [{"ride": r, "template": t} for r, t in cases])
    for (r, t), j in zip(cases, js):
        assert j == {"kind": P.kind(r), "category": P.category(r), "name": P.name(r, t)}, (t, r["name"])


def test_logs_never_leave_with_a_publish(tmp_path):
    """Uploads carry the FIT, the name, the description and the chart; never the ride's events or any log."""
    from justwatts.config import Config
    from justwatts import ridechart
    secret = "LOG-MARKER-1234"
    cfg = Config()
    cfg.data = tmp_path
    cfg.rides.mkdir(parents=True)
    r = ride()
    r["events"] = [{"t": 1, "line": secret}]
    (cfg.rides / "r1.json").write_text(json.dumps(r))
    (tmp_path / "live").mkdir()
    (tmp_path / "live" / "events.log").write_text(secret)
    (tmp_path / "debug").mkdir()
    (tmp_path / "debug" / "devices.log").write_text(secret)
    sent = []

    class Spy(FakeConn):
        def upload(self, fit, meta):
            sent.append(fit)
            sent.append(json.dumps([meta.name, meta.description, meta.filename, meta.extra]).encode())
            return {"activity_id": 1}

    P.run(cfg, "r1", ["garmin", "strava", "intervals"], out=lambda *_: None,
          conns={s: Spy(s, [{}]) for s in ("garmin", "strava", "intervals")})
    sent.append(ridechart.render(r) or b"")
    assert len(sent) == 7 and not any(secret.encode() in b for b in sent)
