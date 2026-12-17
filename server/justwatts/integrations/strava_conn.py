"""Strava on the integration framework: wraps StravaLink (OAuth, relay, upload + poll) unchanged."""
from __future__ import annotations

import re
import urllib.error

from ..strava import StravaError, StravaLink
from .base import AUTH, BLOCKED, DUPLICATE, TEMPORARY, Connector, IntegrationError, RideMeta, kind_for_status


def classify(msg: str) -> str:
    if "not connected" in msg or "set up your own" in msg or "OAuth" in msg:
        return AUTH
    m = re.search(r"\((\d{3})\)", msg)
    if m:
        code = int(m[1])
        if "token" in msg and code in (400, 401, 403):
            return AUTH  # refresh refused: the rider revoked access
        return kind_for_status(code)
    return TEMPORARY


class StravaConnector(Connector):
    id, name = "strava", "Strava"
    connect_kind = "oauth"
    connect_url = "/api/strava/connect"

    def __init__(self, link: StravaLink):
        self.link = link

    def status(self) -> dict:
        st = self.link.status()
        ath = st.get("athlete") or {}
        return {"connected": bool(st["connected"]), "configured": bool(st["configured"]), "account": ath.get("name") or None,
                "mode": st.get("mode")}

    def describe(self) -> dict:
        d = super().describe()
        d["connect"]["url"] = self.connect_url
        return d

    def connect(self, fields: dict) -> dict:
        return {"redirect": self.connect_url}

    def disconnect(self) -> None:
        self.link.disconnect()

    def secrets(self) -> list[str]:
        tok, app = self.link._read(self.link.token_file), self.link._read(self.link.app_file)
        return [str(v) for v in (tok.get("access_token"), tok.get("refresh_token"), app.get("client_secret")) if v]

    def upload(self, fit: bytes, meta: RideMeta) -> dict:
        """Find first, upload last: a matching activity (Garmin's forwarded copy, an earlier run) is updated with
        the name and type; when Garmin forwards rides here and its copy has not arrived yet, wait for it (a
        temporary failure, retried) rather than upload a duplicate."""
        from ..publish import INDOOR, STRAVA_TYPE
        extra = meta.extra or {}
        typ = STRAVA_TYPE[extra.get("kind") or INDOOR]
        try:
            found = self.link.find_activity(meta.start_ms, extra.get("duration_s"))
            if found:
                self.link.update_activity(found, meta.name, typ["sport_type"], typ["trainer"], meta.description)
                return {"activity_id": found, "url": f"https://www.strava.com/activities/{found}", "duplicate": True,
                        "adopted": True}
            if "strava" in (extra.get("forwarded") or []):
                raise IntegrationError(TEMPORARY, "waiting for Garmin's copy to reach Strava")
            res = self.link.upload(fit, meta.name, meta.description, meta.ride_id, sport_type=typ["sport_type"])
        except StravaError as e:
            raise IntegrationError(classify(str(e)), str(e)) from None
        except (urllib.error.URLError, OSError) as e:
            raise IntegrationError(TEMPORARY, f"network: {getattr(e, 'reason', e)}") from None
        aid = res.get("activity_id")
        url = f"https://www.strava.com/activities/{aid}" if aid else None
        if res.get("ok"):
            return {"activity_id": aid, "url": url, "duplicate": bool(res.get("duplicate"))}
        err = str(res.get("error") or "upload failed")
        if "still processing" in err:
            raise IntegrationError(TEMPORARY, err)
        raise IntegrationError(DUPLICATE if "duplicate" in err.lower() else BLOCKED, err)
