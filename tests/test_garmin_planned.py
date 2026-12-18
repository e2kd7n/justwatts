"""Scheduled rides from the Garmin Connect calendar, and connectapi calls with the query as params
(garminconnect 0.3+ refuses a "?" in the path)."""
import pytest

from justwatts.integrations import planned as P
from justwatts.integrations.base import AUTH, IntegrationError
from justwatts.integrations.garmin_conn import GarminConnector


def step(k, secs, tt="no.target", a=None, b=None, z=None, cond="time", **kw):
    return {"type": "ExecutableStepDTO", "stepType": {"stepTypeKey": k}, "endCondition": {"conditionTypeKey": cond},
            "endConditionValue": secs, "targetType": {"workoutTargetTypeKey": tt},
            "targetValueOne": a, "targetValueTwo": b, "zoneNumber": z, **kw}


WK = {"workoutName": "Sweet spot", "estimatedDurationInSecs": 2700, "description": "steady",
      "workoutSegments": [{"workoutSteps": [
          step("warmup", 600, "power.zone", z=2),
          {"type": "RepeatGroupDTO", "numberOfIterations": 3,
           "workoutSteps": [step("interval", 480, "power.zone", 200, 220), step("recovery", 120)]},
          step("cooldown", 300, "heart.rate.zone", z=1)]}]}


def test_from_garmin_targets_and_repeats():
    assert P.from_garmin(WK) == "10m 65%, 3x(8m 210w, 2m free), 5m free"
    pct = {"workoutSegments": [{"workoutSteps": [step("interval", 300, "power.zone", 88, 94, targetValueUnit="percent"),
                                                 step("interval", 60, "power.zone", 1.2, 1.2),
                                                 step("other", None, cond="lap.button")]}]}
    assert P.from_garmin(pct) == "5m 91%, 1m 120%, 5m free"
    assert P.from_garmin({"workoutSegments": []}) is None and P.from_garmin(None) is None
    assert P.garmin_is_ride("indoor_cycling") and P.garmin_is_ride({"sportTypeKey": "road_biking"}) and not P.garmin_is_ride("running")


class FakeG:
    def __init__(self, items, workout=WK, fail=None):
        self.items, self.workout, self.fail, self.calls = items, workout, fail, []

    def connectapi(self, path, params=None):
        assert "?" not in path  # garminconnect 0.3: "Invalid API path"
        self.calls.append((path, params))
        if self.fail and self.fail in path:
            raise Exception("401 Unauthorized")
        return {"calendarItems": self.items} if path.startswith("/calendar-service") else self.workout


class Link:
    def __init__(self, g):
        self.g = g

    def linked(self):
        return True

    def client(self):
        return self.g


def test_planned_reads_the_days_rides(tmp_path):
    g = FakeG([{"date": "2026-12-17", "itemType": "workout", "workoutId": 99, "sportTypeKey": "cycling", "title": "SS"},
               {"date": "2026-12-17", "itemType": "workout", "workoutId": 98, "sportTypeKey": "running"},
               {"date": "2026-12-18", "itemType": "workout", "workoutId": 97, "sportTypeKey": "cycling"},
               {"date": "2026-12-17", "itemType": "activity", "id": 5}])
    c = GarminConnector(Link(g), tmp_path)
    assert c.planned_workouts and c.describe()["caps"]["planned"] is True
    out = c.planned("2026-12-17")
    assert out == [{"id": "99", "name": "Sweet spot", "date": "2026-12-17", "text": "10m 65%, 3x(8m 210w, 2m free), 5m free",
                    "duration_s": 2700, "description": "steady", "structured": True}]
    assert g.calls[0] == ("/calendar-service/year/2026/month/11", None)   # 0-based month
    assert g.calls[1] == ("/workout-service/workout/99", None)


def test_planned_without_structure_is_a_free_ride(tmp_path):
    g = FakeG([{"date": "2026-12-17", "itemType": "workout", "workoutId": 1, "sportTypeKey": "cycling", "title": "Easy", "duration": 3600}],
              workout={"workoutName": "Easy"})
    assert GarminConnector(Link(g), tmp_path).planned("2026-12-17")[0]["text"] == "60m free"


def test_expired_sign_in_is_reported(tmp_path):
    g = FakeG([], fail="calendar")
    with pytest.raises(IntegrationError) as e:
        GarminConnector(Link(g), tmp_path).planned("2026-12-17")
    assert e.value.kind == AUTH


def test_query_goes_as_params(tmp_path):
    g = FakeG([])
    c = GarminConnector(Link(g), tmp_path)
    c._get(g, "/weight-service/weight/dateRange?startDate=2025-12-17&endDate=2026-12-17")
    assert g.calls[-1] == ("/weight-service/weight/dateRange", {"startDate": "2025-12-17", "endDate": "2026-12-17"})
