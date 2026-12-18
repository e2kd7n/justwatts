"""Garmin Connect on the integration framework: wraps GarminLink (python-garminconnect, local tokens).

Connect from the page: email + password go straight to Garmin through python-garminconnect, then the MFA
code if Garmin asks for one. Only the OAuth tokens it dumps are kept (the token dir, as with
`justwatts login-garmin`); the password is never written anywhere. The pending MFA login lives in memory
for 5 minutes.
"""
from __future__ import annotations

import re
import threading
import urllib.parse
import time
from pathlib import Path
from typing import Any, Callable

from ..garmin import DISABLED_MSG
from . import importing as I
from . import planned as P
from .base import AUTH, BLOCKED, DUPLICATE, TEMPORARY, Connector, IntegrationError, RideMeta

MFA_TTL_S = 300


def classify(msg: str) -> str:
    low = msg.lower()
    if "409" in msg or "duplicate" in low:
        return DUPLICATE
    if "429" in msg or "too many" in low or "rate limit" in low:
        return TEMPORARY
    if re.search(r"\b401\b", msg) or "unauthor" in low or "authenticat" in low or "login" in low or "expired" in low:
        return AUTH
    if re.search(r"\b403\b", msg) or "forbidden" in low or "captcha" in low or "cloudflare" in low:
        return BLOCKED
    if re.search(r"\b4\d\d\b", msg) and not re.search(r"\b(408|425)\b", msg):
        return BLOCKED
    return TEMPORARY


class GarminConnector(Connector):
    id, name = "garmin", "Garmin Connect"
    official = False
    connect_kind = "fields"
    imports = True
    planned_workouts = True  # the day's scheduled rides from the Garmin Connect calendar
    fields = [{"name": "email", "label": "Garmin email", "secret": False},
              {"name": "password", "label": "Garmin password", "secret": True, "help": "Sent to Garmin once, never stored"},
              {"name": "mfa_code", "label": "Code from Garmin", "secret": False, "step": "mfa"}]

    def __init__(self, link, rides: Path, enabled: bool = True, garmin_factory: Callable[..., Any] | None = None,
                 clock: Callable[[], float] = time.time):
        self.link = link  # GarminLink or a test fake with linked() / upload(path)
        self.rides = Path(rides)
        self.enabled = enabled
        self.factory = garmin_factory
        self.clock = clock
        self._pending: tuple[Any, Any, float] | None = None
        self._lock = threading.Lock()

    def status(self) -> dict:
        linked = bool(self.enabled and self.link.linked())
        return {"connected": linked, "enabled": self.enabled, "account": None,
                "mfa_pending": bool(self._pending and self.clock() - self._pending[2] < MFA_TTL_S)}

    def _garmin(self):
        if self.factory:
            return self.factory
        try:
            from garminconnect import Garmin
        except ImportError:
            raise IntegrationError(BLOCKED, "garminconnect not installed: pip install 'justwatts[garmin]'") from None
        return Garmin

    def connect(self, fields: dict) -> dict:
        if not self.enabled:
            raise IntegrationError(BLOCKED, DISABLED_MSG)
        code = str(fields.get("mfa_code") or "").strip()
        with self._lock:
            if code:
                p = self._pending
                if not p or self.clock() - p[2] >= MFA_TTL_S:
                    self._pending = None
                    raise IntegrationError(AUTH, "the sign-in timed out; enter your email and password again")
                g, state, _ = p
                try:
                    g.resume_login(state, code)
                except Exception as e:  # noqa: BLE001
                    raise IntegrationError(classify(str(e)) if "429" in str(e) else AUTH, f"Garmin refused the code: {e}"[:200]) from None
                self._pending = None
                return self._save(g)
            email, pw = str(fields.get("email") or "").strip(), str(fields.get("password") or "")
            if not email or not pw:
                raise IntegrationError(AUTH, "enter your Garmin email and password")
            Garmin = self._garmin()
            try:
                g = Garmin(email=email, password=pw, return_on_mfa=True)
                res = g.login()
            except IntegrationError:
                raise
            except Exception as e:  # noqa: BLE001
                k = classify(str(e))
                raise IntegrationError(AUTH if k in (DUPLICATE, BLOCKED) and "403" not in str(e) else k,
                                       f"Garmin sign-in failed: {e}"[:200]) from None
            if isinstance(res, tuple) and res and res[0] == "needs_mfa":
                self._pending = (g, res[1], self.clock())
                return {"mfa_required": True}
            return self._save(g)

    def _save(self, g) -> dict:
        tokens = Path(self.link.tokens)
        tokens.mkdir(parents=True, exist_ok=True)
        dumper = getattr(g, "client", None) or getattr(g, "garth", None)  # as `justwatts login-garmin` does
        dumper.dump(str(tokens))
        if hasattr(self.link, "reset"):
            self.link.reset()
        return {"connected": True}

    def disconnect(self) -> None:
        tokens = Path(getattr(self.link, "tokens", "") or "")
        if tokens.name and tokens.is_dir():
            for f in tokens.glob("*.json"):  # whatever token files python-garminconnect wrote
                f.unlink(missing_ok=True)
        if hasattr(self.link, "reset"):
            self.link.reset()

    # ---------- import: the same connectapi paths as the web (python-garminconnect's connectapi / download) ----------
    def _client(self):
        if not self.enabled:
            raise IntegrationError(BLOCKED, DISABLED_MSG)
        if not self.link.linked():
            raise IntegrationError(AUTH, "not signed in to Garmin")
        try:
            return self.link.client()
        except Exception as e:  # noqa: BLE001
            raise IntegrationError(classify(str(e)), f"Garmin: {e}"[:200]) from None

    @staticmethod
    def _fn(g, name: str):
        """python-garminconnect moved connectapi/download between versions: Garmin, Garmin.client, Garmin.garth."""
        for o in (g, getattr(g, "client", None), getattr(g, "garth", None)):
            f = getattr(o, name, None) if o is not None else None
            if callable(f):
                return f
        raise IntegrationError(BLOCKED, f"this garminconnect has no {name}; update it: pip install -U garminconnect")

    def _get(self, g, path: str):
        """GET a connectapi path. The query goes as params: garminconnect 0.3+ refuses a "?" in the path, and the
        older garth connectapi passes params through to requests the same way."""
        f = self._fn(g, "connectapi")
        base, _, query = path.partition("?")
        try:
            return f(base, params=dict(urllib.parse.parse_qsl(query))) if query else f(base)
        except Exception as e:  # noqa: BLE001
            raise IntegrationError(classify(str(e)), f"Garmin: {e}"[:160]) from None

    def import_profile(self) -> dict:
        g = self._client()
        today = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        year_ago = time.strftime("%Y-%m-%d", time.gmtime(self.clock() - 365 * 86400))
        paths = {"settings": "/userprofile-service/userprofile/user-settings",
                 "weight": f"/weight-service/weight/dateRange?startDate={year_ago}&endDate={today}",
                 "ftp": "/biometric-service/biometric/latestFunctionalThresholdPower/CYCLING",
                 "zones": "/biometric-service/heartRateZones",
                 "lactate": "/biometric-service/biometric/latestLactateThreshold"}
        pieces: dict[str, dict] = {}
        for k, path in paths.items():
            try:
                pieces[k] = {"ok": True, "json": self._get(g, path)}
            except IntegrationError as e:
                pieces[k] = {"ok": False, "error": str(e), "kind": e.kind}
        try:
            name = (self._get(g, "/userprofile-service/socialProfile") or {}).get("displayName") or getattr(g, "display_name", None)
            pieces["rhr"] = {"ok": True, "json": self._get(g, f"/wellness-service/wellness/dailyHeartRate/{name}?date={today}")} if name \
                else {"ok": False, "error": "no displayName"}
        except IntegrationError as e:
            pieces["rhr"] = {"ok": False, "error": str(e), "kind": e.kind}
        if all(not p["ok"] for p in pieces.values()) and any(p.get("kind") == AUTH for p in pieces.values()):
            raise IntegrationError(AUTH, "Garmin sign-in expired; connect Garmin again")
        return I.garmin_profile(pieces)

    def import_list(self, since: str, until: str, start: int = 0) -> dict:
        g = self._client()
        q = f"startDate={since}&endDate={until}&start={int(start)}&limit=50&activityType=cycling"
        raw = self._get(g, f"/activitylist-service/activities/search/activities?{q}")
        raw = raw if isinstance(raw, list) else (raw or {}).get("activityList") or [] if isinstance(raw, dict) else []
        items = [x for x in (I.garmin_activity(a) for a in raw) if x]
        return {"items": items, "skipped": len(raw) - len(items), "more": len(raw) >= 50, "next": int(start) + len(raw)}

    # ---------- planned: scheduled workouts on the Garmin Connect calendar ----------
    def planned(self, day: str) -> list[dict]:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
            raise IntegrationError(BLOCKED, "bad day")
        g = self._client()
        y, m = int(day[:4]), int(day[5:7])
        cal = self._get(g, f"/calendar-service/year/{y}/month/{m - 1}") or {}  # month is 0-based, as the web app sends it
        out = []
        for it in cal.get("calendarItems") or [] if isinstance(cal, dict) else []:
            if not isinstance(it, dict) or str(it.get("date") or "")[:10] != day:
                continue
            kind = it.get("itemType")
            if kind not in ("workout", "fbtAdaptiveWorkout") or not P.garmin_is_ride(it.get("sportTypeKey")):
                continue
            wk = None
            try:
                if kind == "workout" and re.fullmatch(r"\d{1,20}", str(it.get("workoutId") or "")):
                    wk = self._get(g, f"/workout-service/workout/{it['workoutId']}")
                elif kind == "fbtAdaptiveWorkout" and re.fullmatch(r"[\w-]{8,64}", str(it.get("workoutUuid") or "")):
                    wk = self._get(g, f"/workout-service/fbt-adaptive/{it['workoutUuid']}")
            except IntegrationError as e:
                if e.kind == AUTH:
                    raise
            secs = (wk or {}).get("estimatedDurationInSecs") or it.get("duration")
            text = P.from_garmin(wk) or P.free_for(secs)
            if not text:
                continue
            out.append({"id": str(it.get("workoutId") or it.get("workoutUuid") or it.get("id")),
                        "name": str((wk or {}).get("workoutName") or it.get("title") or "Planned ride")[:120],
                        "date": day, "text": text, "duration_s": secs,
                        "description": str((wk or {}).get("description") or "")[:2000],
                        "structured": bool(P.from_garmin(wk))})
        return out

    def import_fit(self, activity_id: str) -> bytes:
        if not re.fullmatch(r"\d{1,20}", str(activity_id)):
            raise IntegrationError(BLOCKED, "bad activity id")
        g = self._client()
        f = self._fn(g, "download")
        try:
            data = f(f"/download-service/files/activity/{activity_id}")
        except Exception as e:  # noqa: BLE001
            raise IntegrationError(classify(str(e)), f"Garmin: {e}"[:160]) from None
        try:
            return I.fit_from_zip(data)
        except ValueError as e:
            raise IntegrationError(BLOCKED, f"Garmin file: {e}") from None

    def upload(self, fit: bytes, meta: RideMeta) -> dict:
        if not self.enabled:
            raise IntegrationError(BLOCKED, DISABLED_MSG)
        if not self.link.linked():
            raise IntegrationError(AUTH, "not signed in to Garmin")
        from ..server import atomic_write  # FIT always kept locally (as before)
        path = self.rides / meta.filename
        atomic_write(path, fit)
        res = self.link.upload(path) or {}
        if res.get("disabled"):
            raise IntegrationError(BLOCKED, str(res.get("error") or DISABLED_MSG))
        if not res.get("ok"):
            err = str(res.get("error") or "upload failed")
            raise IntegrationError(classify(err), err)
        aid = res.get("activityId")
        return {"activity_id": aid, "duplicate": bool(res.get("duplicate")),
                "url": f"https://connect.garmin.com/modern/activity/{aid}" if aid else None}
