"""Publishing a ride: what kind of ride it was, what to call it, and how to find a copy that is already there.

One rule for every service: look for an activity that matches the ride first and update it; upload only when
nothing matches. Garmin Connect forwards a new activity to Strava, intervals.icu and TrainingPeaks within
seconds, so a blind upload to those makes a duplicate. Matching is by start time (within MATCH_S) and, when both
sides know it, duration (within 20 %).
"""
from __future__ import annotations

import datetime as dt
from typing import Iterable

from . import history as H

MATCH_S = 120            # starts this close are the same ride
INDOOR, VIRTUAL = "indoor", "virtual"
DEFAULT_NAMES = ("", "Just Watts ride", "Just ride")

# Workouts and free rides on the trainer are indoor rides; VirtualRide is for courses and open-world rides.
STRAVA_TYPE = {INDOOR: {"sport_type": "Ride", "trainer": True}, VIRTUAL: {"sport_type": "VirtualRide", "trainer": True}}
INTERVALS_TYPE = {INDOOR: {"type": "Ride", "trainer": True}, VIRTUAL: {"type": "VirtualRide", "trainer": True}}
GARMIN_TYPE = {INDOOR: {"typeId": 25, "typeKey": "indoor_cycling", "parentTypeId": 2},
               VIRTUAL: {"typeId": 152, "typeKey": "virtual_ride", "parentTypeId": 2}}


def kind(ride: dict) -> str:
    """Course and open-world rides are virtual; workouts and free rides are indoor."""
    return VIRTUAL if ride.get("course") or H._on_course(ride.get("samples") or []) else INDOOR


# Workout categories by %FTP (lower bound). Sweet Spot sits across Coggan Z3/Z4, so these are not ZONES.
BANDS = ((1.21, "Anaerobic"), (1.06, "VO2max"), (0.95, "Threshold"), (0.84, "Sweet Spot"), (0.76, "Tempo"),
         (0.56, "Endurance"), (0.0, "Recovery"))
SHARE = {"Anaerobic": 0.04, "VO2max": 0.08, "Threshold": 0.15, "Sweet Spot": 0.20, "Tempo": 0.20}


def category(ride: dict) -> str | None:
    """What the ride trained: the hardest band that held its share of the ride (4 % of the time above 121 % FTP,
    8 % in VO2max, 15 % at threshold, 20 % sweet spot or tempo), else Endurance or Recovery by IF.
    None for rides under 5 minutes or without an FTP."""
    s = ride.get("samples") or []
    ftp = ride.get("ftp")
    if len(s) < 300 or not ftp:
        return None
    time_in = dict.fromkeys(SHARE, 0)
    for x in s:
        band = next(b for lo, b in BANDS if x[2] / ftp >= lo)
        if band in time_in:
            time_in[band] += 1
    for _, band in BANDS:
        if band in SHARE and time_in[band] / len(s) >= SHARE[band]:
            return band
    return "Recovery" if H.summarize(ride)["IF"] < 0.55 else "Endurance"


def duration_text(seconds: float) -> str:
    m = int(round(seconds / 60))
    return f"{m // 60}h{m % 60:02d}" if m >= 60 else f"{m} min"


def name(ride: dict, template: str = "{workout}") -> str:
    """The activity name: the template with {workout} {category} {duration} {kind}. A ride with no workout or
    course name falls back to "<category> <duration>" (e.g. "Endurance 1h05")."""
    s = ride.get("samples") or []
    dur = (s[-1][0] - s[0][0]) / 1000 if len(s) > 1 else 0
    cat = category(ride) or ("Virtual ride" if kind(ride) == VIRTUAL else "Indoor ride")
    workout = str(ride.get("name") or "").strip()
    if workout in DEFAULT_NAMES:
        workout = ""
    vals = {"workout": workout, "category": cat, "duration": duration_text(dur),
            "kind": "Virtual ride" if kind(ride) == VIRTUAL else "Indoor ride"}
    fallback = f"{cat} {vals['duration']}"
    if not workout and "{workout}" in (template or "{workout}"):
        return fallback
    try:
        out = (template or "{workout}").format(**vals).strip(" -·|")
    except (KeyError, IndexError, ValueError):
        out = workout
    return out[:120] or fallback


def ride_span(ride: dict) -> tuple[int | None, float | None]:
    """(start ms, duration s) of a ride, for matching."""
    s = ride.get("samples") or []
    start = ride.get("start") or (s[0][0] if s else None)
    return start, ((s[-1][0] - s[0][0]) / 1000 if len(s) > 1 else None)


def parse_time_ms(value) -> int | None:
    """An activity's start as epoch ms: ISO 8601 ('2026-12-17T07:01:02Z'), Garmin's '2026-12-17 07:01:02' (GMT),
    or epoch seconds/ms."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value if value > 1e11 else value * 1000)
    txt = str(value).strip().replace(" ", "T")
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        t = dt.datetime.fromisoformat(txt)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp() * 1000)


def matches(start_ms: int, dur_s: float | None, cand_start_ms: int | None, cand_dur_s: float | None) -> bool:
    if cand_start_ms is None or abs(cand_start_ms - start_ms) > MATCH_S * 1000:
        return False
    if dur_s and cand_dur_s:
        return abs(cand_dur_s - dur_s) <= max(120.0, 0.2 * dur_s)
    return True


def best_match(start_ms: int | None, dur_s: float | None, candidates: Iterable[tuple[object, int | None, float | None]]):
    """The id of the candidate (id, start ms, duration s) closest in start time that matches, else None."""
    if not start_ms:
        return None
    hits = [(abs(st - start_ms), cid) for cid, st, d in candidates if matches(start_ms, dur_s, st, d)]
    return min(hits, key=lambda h: h[0])[1] if hits else None


def ride_meta(ride: dict, description: str, template: str = "{workout}", forwarded: Iterable[str] = ()):
    """Everything an upload needs besides the FIT bytes: name, description, start, and in extra the ride's
    duration, kind (indoor | virtual) and the services Garmin forwards to (which wait for Garmin's copy)."""
    from .integrations.base import RideMeta
    start, dur = ride_span(ride)
    return RideMeta(ride["id"], name(ride, template), description, start, f"{H.file_base(ride)}.fit",
                    {"duration_s": dur, "kind": kind(ride), "forwarded": sorted(forwarded)})


# ---------- `justwatts publish`: one ride, now, without the server ----------
SERVICES = ("garmin", "strava", "intervals")
WAIT_S, WAIT_TRIES = 15, 12   # how long a forwarded service waits for Garmin's copy: up to 3 minutes


def _connectors(cfg) -> dict:
    from .garmin import GarminLink
    from .integrations.garmin_conn import GarminConnector
    from .integrations.intervals import IntervalsConnector
    from .integrations.strava_conn import StravaConnector
    from .strava import StravaLink
    return {"garmin": GarminConnector(GarminLink(cfg.garmin_tokens, enabled=cfg.garmin_enabled), cfg.rides,
                                      enabled=cfg.garmin_enabled),
            "strava": StravaConnector(StravaLink(cfg.data)),
            "intervals": IntervalsConnector(cfg.data / "integrations")}


def _settings(cfg) -> dict:
    import json

    from .server import SETTINGS_DEFAULTS
    try:
        stored = json.loads((cfg.data / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    return {**SETTINGS_DEFAULTS, **{k: v for k, v in stored.items() if k in SETTINGS_DEFAULTS}}


def load_ride(cfg, rid: str | None) -> dict | None:
    """A saved ride by id, or the newest one (rid None or "last")."""
    import json
    files = [cfg.rides / f"{rid}.json"] if rid and rid != "last" else \
        sorted(cfg.rides.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(r, dict) and r.get("samples"):
            r.setdefault("id", f.stem)
            return r
    return None


def run(cfg, rid: str | None, to: list[str] | None = None, template: str | None = None, dry_run: bool = False,
        out=print, sleep=None, conns: dict | None = None) -> int:
    """Publish one ride to each service: update the matching activity there, or upload when there is none.
    Garmin goes first; services Garmin forwards to wait for its copy instead of getting a second one."""
    import json
    import time

    from .integrations.base import IntegrationError, TEMPORARY
    from .server import atomic_write, safe_id
    from .strava import summary_text
    sleep = sleep or time.sleep
    ride = load_ride(cfg, rid)
    if ride is None:
        out(f"no ride {rid or ''}".strip())
        return 1
    settings = _settings(cfg)
    conns = conns or _connectors(cfg)
    connected = [s for s in SERVICES if _connected(conns[s])]
    targets = [s for s in (to or connected) if s in conns]
    missing = [s for s in targets if s not in connected]
    if missing:
        out(f"not connected: {', '.join(missing)} (connect in Settings first)")
        targets = [s for s in targets if s in connected]
    try:
        syncs = json.loads((cfg.data / "integrations" / "state.json").read_text(encoding="utf-8")).get("garmin", {}).get("syncs_to") or []
    except (OSError, ValueError, AttributeError):
        syncs = []
    meta_file = cfg.rides / "meta" / f"{safe_id(ride['id'])}.json"
    try:
        rmeta = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rmeta = {}
    on_garmin = "garmin" in targets or bool(rmeta.get("garmin"))  # going there now, or already went
    forwarded = [s for s in syncs if s in SERVICES and s != "garmin"] if on_garmin else []
    d = H.detail(ride, H.active_hr_zones(settings)["floors"], rmeta)
    base = (settings.get("shareBaseUrl") or "").rstrip("/")
    desc = summary_text(d, f"{base}/share/{ride['id']}.png" if base else None, rmeta.get("description"),
                        settings.get("creditLine", True) is not False, settings.get("publishStats", True) is not False)
    m = ride_meta(ride, desc, template or settings.get("publishName") or "{workout}", forwarded)
    out(f"{ride['id']}: \"{m.name}\" ({m.extra['kind']}, {duration_text(m.extra['duration_s'] or 0)})")
    if forwarded:
        out(f"Garmin forwards to: {', '.join(forwarded)} (those get updated, not uploaded)")
    if dry_run:
        for svc in targets:
            found = _find(conns[svc], m)
            out(f"  {svc}: {'update ' + str(found) if found else 'wait for Garmin copy' if svc in forwarded else 'upload'}")
        return 0
    fit = H.fit_encode(ride)
    code = 0
    for svc in targets:
        for attempt in range(WAIT_TRIES if svc in forwarded else 1):
            try:
                res = conns[svc].upload(fit, m) or {}
            except IntegrationError as e:
                if e.kind == TEMPORARY and svc in forwarded and attempt < WAIT_TRIES - 1:
                    sleep(WAIT_S)
                    continue
                out(f"  {svc}: failed ({e.kind}): {e}")
                code = 2
                break
            verb = "updated" if res.get("adopted") else "already there" if res.get("duplicate") else "uploaded"
            out(f"  {svc}: {verb} {res.get('url') or res.get('activity_id') or ''}".rstrip())
            if res.get("activity_id"):
                rmeta.update({svc: res["activity_id"], f"{svc}_at": int(time.time() * 1000)})
                atomic_write(meta_file, json.dumps(rmeta).encode())
            break
    return code


def _connected(c) -> bool:
    try:
        return bool(c.status().get("connected"))
    except Exception:  # noqa: BLE001
        return False


def _find(c, m):
    try:
        if c.id == "garmin":
            return c.link.find_activity(m.start_ms, m.extra.get("duration_s"), tries=1)
        return getattr(c, "link", c).find_activity(m.start_ms, m.extra.get("duration_s"))
    except Exception as e:  # noqa: BLE001
        return f"(lookup failed: {e})"[:120]
