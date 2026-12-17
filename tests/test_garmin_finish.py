"""Garmin upload extras: name the activity after the workout and attach a ride chart."""
import json
from pathlib import Path

from justwatts import ridechart
from justwatts.integrations.base import RideMeta
from justwatts.integrations.garmin_conn import GarminConnector


class FinishLink:
    def __init__(self, tokens, activity_id=42, found=None, existing=None):
        self.tokens = Path(tokens)
        self.tokens.mkdir(parents=True, exist_ok=True)
        (self.tokens / "garmin_tokens.json").write_text("{}")
        self.result = {"ok": True, "activityId": activity_id}
        self.found = found          # what the lookup after an upload finds
        self.existing = existing    # what is already on Garmin before the upload
        self.uploads = 0
        self.finished = []

    def linked(self):
        return True

    def upload(self, path):
        self.uploads += 1
        return dict(self.result)

    def reset(self):
        pass

    def find_activity(self, start_ms, duration_s=None, tries=6):
        return self.existing if tries == 1 else self.found

    def finish(self, aid, name, image, type_dto=None, description=None, replace_any=True):
        self.finished.append((aid, name, Path(image) if image else None))
        self.extras = {"type": type_dto, "description": description if replace_any else None}
        return {"updated": True, "image": bool(image)}


def ride(rid="r1", name="Sweet Spot 3x8"):
    steps = [{"d": 120, "a": 0.5, "b": 0.75, "u": "%"}, {"d": 240, "a": 0.9, "b": 0.9, "u": "%"}, {"d": 60, "free": True}]
    samples = [[1_700_000_000_000 + i * 1000, i, 200 + (i % 7), 90, 130, 30] for i in range(420)]
    return {"id": rid, "name": name, "ftp": 250, "steps": steps, "samples": samples, "start": samples[0][0]}


def setup(tmp_path, **kw):
    rides = tmp_path / "rides"
    rides.mkdir()
    r = ride()
    (rides / "r1.json").write_text(json.dumps(r))
    link = FinishLink(tmp_path / "tokens", **kw)
    return GarminConnector(link, rides), link, r


def test_names_activity_and_attaches_generated_chart(tmp_path):
    g, link, r = setup(tmp_path)
    out = g.upload(b"fit", RideMeta("r1", r["name"], "", r["start"], "r1.fit"))
    assert out["activity_id"] == 42
    (aid, name, image), = link.finished
    assert (aid, name) == (42, "Sweet Spot 3x8")
    assert image.read_bytes().startswith(b"\x89PNG")


def test_prefers_share_card_when_the_page_made_one(tmp_path):
    g, link, r = setup(tmp_path)
    card = tmp_path / "rides" / "cards" / "r1.png"
    card.parent.mkdir()
    card.write_bytes(b"\x89PNG card")
    g.upload(b"fit", RideMeta("r1", r["name"], "", r["start"], "r1.fit"))
    assert link.finished[0][2] == card


def test_looks_up_activity_when_upload_answer_has_no_id(tmp_path):
    g, link, r = setup(tmp_path, activity_id=None, found=777)
    out = g.upload(b"fit", RideMeta("r1", r["name"], "", r["start"], "r1.fit"))
    assert out["activity_id"] == 777 and link.finished[0][0] == 777


def test_default_name_is_not_written(tmp_path):
    g, link, r = setup(tmp_path)
    g.upload(b"fit", RideMeta("r1", "Just Watts ride", "", r["start"], "r1.fit"))
    assert link.finished[0][1] is None


def test_duplicate_upload_is_left_alone(tmp_path):
    g, link, r = setup(tmp_path)
    link.result = {"ok": True, "duplicate": True}
    g.upload(b"fit", RideMeta("r1", r["name"], "", r["start"], "r1.fit"))
    assert link.finished == []


def test_chart_needs_some_samples():
    assert ridechart.render({"samples": [[0, 0, 100, 90, 0]] * 3, "ftp": 250}) is None
    assert ridechart.render(ride()).startswith(b"\x89PNG")


def test_existing_activity_is_updated_not_uploaded(tmp_path):
    g, link, r = setup(tmp_path, existing=555)
    out = g.upload(b"fit", RideMeta("r1", r["name"], "summary", r["start"], "r1.fit", {"kind": "indoor"}))
    assert link.uploads == 0
    assert out["activity_id"] == 555 and out["adopted"]
    assert link.finished[0][:2] == (555, "Sweet Spot 3x8")
    assert link.extras["type"]["typeKey"] == "indoor_cycling"
    assert link.extras["description"] is None  # never over an activity this upload did not make


def test_new_upload_gets_type_and_description(tmp_path):
    g, link, r = setup(tmp_path)
    g.upload(b"fit", RideMeta("r1", r["name"], "summary", r["start"], "r1.fit", {"kind": "virtual"}))
    assert link.uploads == 1
    assert link.extras == {"type": {"typeId": 152, "typeKey": "virtual_ride", "parentTypeId": 2}, "description": "summary"}
