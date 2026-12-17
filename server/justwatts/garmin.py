"""Garmin Connect link via the unofficial python-garminconnect package (optional extra [garmin]).

Tokens live in a directory created by `justwatts login-garmin`. Nothing here runs unless the
page asks for an upload or HR zones. FIT files are always saved locally first.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class GarminError(Exception):
    pass


DISABLED_MSG = "Garmin is disabled for this server (JUSTWATTS_GARMIN=off, or a non-default data dir without JUSTWATTS_GARMIN_TOKENS)"


class GarminLink:
    def __init__(self, tokens: Path, enabled: bool = True):
        self.tokens = Path(tokens)
        self.enabled = enabled
        self._client = None

    def linked(self) -> bool:
        return self.enabled and self.tokens.exists() and any(self.tokens.iterdir())

    def client(self):
        if not self.enabled:
            raise GarminError(DISABLED_MSG)
        if self._client is None:
            try:
                from garminconnect import Garmin
            except ImportError as e:  # pragma: no cover - depends on install
                raise GarminError("garminconnect not installed: pip install 'justwatts[garmin]'") from e
            g = Garmin()
            g.login(str(self.tokens))
            self._client = g
        return self._client

    def reset(self) -> None:
        self._client = None

    def zones(self) -> dict[str, Any]:
        zs = self.client().get_heart_rate_zones()
        z = next((x for x in zs if x.get("sport") == "CYCLING"), zs[0])
        return {
            "floors": [z[f"zone{i}Floor"] for i in range(1, 6)],
            "max": z.get("maxHeartRateUsed"),
            "lthr": z.get("lactateThresholdHeartRateUsed"),
        }

    def profile(self) -> dict[str, Any]:
        """FTP, weight and HR zones from the Garmin account, as far as the account has them.
        python-garminconnect exposes these through different calls across versions, so each piece
        is optional."""
        g = self.client()
        out: dict[str, Any] = {}
        try:
            out.update(self.zones())
        except Exception:  # noqa: BLE001
            pass
        data: dict = {}
        for fn in ("get_userprofile_settings", "get_user_profile"):
            if hasattr(g, fn):
                try:
                    res = getattr(g, fn)() or {}
                    data.update(res.get("userData") or res)
                except Exception:  # noqa: BLE001
                    pass
        w = data.get("weight")
        if isinstance(w, (int, float)) and w > 0:
            out["weight_kg"] = round(w / 1000, 1) if w > 1000 else round(float(w), 1)  # grams in the profile
        ftp = None
        for fn in ("get_cycling_ftp",):
            if hasattr(g, fn):
                try:
                    res = getattr(g, fn)()
                    res = res[0] if isinstance(res, list) and res else res
                    ftp = (res or {}).get("functionalThresholdPower") if isinstance(res, dict) else None
                except Exception:  # noqa: BLE001
                    pass
        ftp = ftp or data.get("functionalThresholdPower") or data.get("ftp")
        if isinstance(ftp, (int, float)) and 50 <= ftp <= 600:
            out["ftp"] = round(ftp)
        return out

    def upload(self, path: Path) -> dict[str, Any]:
        """Upload a FIT file. Returns {ok, duplicate?, activityId?, error?}."""
        if not self.enabled:
            return {"ok": False, "disabled": True, "error": DISABLED_MSG}
        try:
            res = self.client().upload_activity(str(path))
        except Exception as e:  # noqa: BLE001 - report any failure to the page
            msg = str(e)
            self.reset()
            if "409" in msg or "Duplicate" in msg:
                return {"ok": True, "duplicate": True}
            return {"ok": False, "error": msg[:300]}
        info: dict[str, Any] = {"ok": True}
        try:
            body = res.json() if hasattr(res, "json") else res
            det = body["detailedImportResult"]
            if det.get("failures"):
                f = det["failures"][0]
                if any(m.get("code") == 202 for m in f.get("messages", [])):
                    return {"ok": True, "duplicate": True}
                return {"ok": False, "error": json.dumps(f)[:300]}
            ok = det.get("successes") or []
            if ok:
                info["activityId"] = ok[0].get("internalId")
        except Exception:  # noqa: BLE001 - response shape varies; upload already succeeded
            pass
        return info

    def find_activity(self, start_ms: int | None, tries: int = 6, wait_s: float = 5.0) -> int | None:
        """Garmin's upload answer often has no activity id (it processes the file afterwards), so look the
        ride up among the newest activities by its start time. None if it doesn't show up in time."""
        if not start_ms:
            return None
        import time
        from datetime import datetime, timezone

        for i in range(tries):
            try:
                for a in self.client().get_activities(0, 10) or []:
                    gmt = a.get("startTimeGMT")
                    if not gmt:
                        continue
                    t = datetime.strptime(gmt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                    if abs(t * 1000 - start_ms) <= 90_000:
                        return a.get("activityId")
            except Exception:  # noqa: BLE001 - try again below
                self.reset()
            if i < tries - 1:
                time.sleep(wait_s)
        return None

    def finish(self, activity_id: int, name: str | None = None, image: Path | None = None) -> dict[str, Any]:
        """After an upload: name the activity and attach a picture. Each part is best effort; the ride is
        already on Garmin, so a failure here is reported, never raised."""
        out: dict[str, Any] = {}
        g = self.client()
        if name:
            try:
                g.set_activity_name(str(activity_id), name[:120])
                out["named"] = True
            except Exception as e:  # noqa: BLE001
                out["name_error"] = str(e)[:200]
        if image is not None and Path(image).is_file():
            try:
                if hasattr(g, "upload_activity_image"):  # garminconnect >= 0.3
                    g.upload_activity_image(activity_id, str(image))
                else:  # older garminconnect: the same call the Connect web app makes
                    url = f"/activity-service/activity/{activity_id}/image"
                    data = Path(image).read_bytes()
                    g.client.post("connectapi", url, files={"file": (Path(image).name, data, "image/png")}, api=True)
                out["image"] = True
            except Exception as e:  # noqa: BLE001
                out["image_error"] = str(e)[:200]
        return out


def interactive_login(tokens: Path) -> None:
    """One-time sign-in. Saves tokens for the server. Prompts on the terminal."""
    from getpass import getpass

    try:
        from garminconnect import Garmin
    except ImportError:
        raise SystemExit("garminconnect not installed: pip install 'justwatts[garmin]'")
    try:
        g = Garmin()
        g.login(str(tokens))
        print("Already signed in.")
    except Exception:  # noqa: BLE001 - no or expired tokens
        email = input("Garmin email: ").strip()
        password = getpass("Garmin password: ")
        g = Garmin(email=email, password=password, prompt_mfa=lambda: input("MFA code: ").strip())
        g.login()
        tokens.mkdir(parents=True, exist_ok=True)
        g.client.dump(str(tokens))
        print(f"Signed in. Tokens saved to {tokens}")
    print("Account:", g.get_full_name())
