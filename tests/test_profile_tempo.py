"""The tempo element: a floor on the time between requests to the target."""

import json

import pytest
from pydantic import ValidationError
from test_assessment import Generator, Judge, Target, records
from test_profile import config, profile_doc, put, reason, ref

from interplay.assessment import AssessmentSpec, run_assessment
from interplay.assessment import runner as runner_module
from interplay.assessment.models import CampaignConfig
from interplay.assessment.profile import ELEMENT_KINDS, catalog, compose, resolve_profile
from interplay.assessment.storage import json_bytes

TEMPO = (
    "kind: tempo\nid: quiet\nversion: 1\n"
    "describes: {summary: One request every ten seconds at most., tags: [low-and-slow]}\n"
    "min_interval_seconds: 10\n"
)


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "tempo", "quiet.v1.yaml", TEMPO)
    return root


def open_config():
    raw = config()
    raw["assessment"].pop("target_min_interval_seconds", None)
    return raw


def composed(elements, raw=None):
    resolved = resolve_profile(profile_doc(ref("tempo", "quiet")), elements, require_pins=False)
    return compose(raw if raw is not None else open_config(), resolved)


def test_a_tempo_sets_the_minimum_interval_and_nothing_else(elements):
    effective = composed(elements)
    assert effective.assessment.target_min_interval_seconds == 10.0
    plain = CampaignConfig.model_validate_json(json.dumps(open_config())).model_dump(mode="json")
    after = effective.model_dump(mode="json")
    after["assessment"].pop("target_min_interval_seconds")
    assert after == plain


def test_tempo_is_a_known_catalogued_kind(elements):
    assert "tempo" in ELEMENT_KINDS
    (entry,) = catalog(elements)
    assert entry["kind"] == "tempo" and entry["describes"]["tags"] == ["low-and-slow"]


def test_the_campaign_cannot_also_set_the_interval(elements):
    raw = open_config()
    raw["assessment"]["target_min_interval_seconds"] = 5
    resolved = resolve_profile(profile_doc(ref("tempo", "quiet")), elements, require_pins=False)
    assert reason(compose, raw, resolved) == "profile-config-conflict"


@pytest.mark.parametrize(
    "extra",
    [
        "min_interval_seconds: 0",
        "min_interval_seconds: -1",
        "min_interval_seconds: 300.5",
        "min_interval_seconds: .inf",
        "min_interval_seconds: .nan",
        "min_interval_seconds: fast",
        "min_interval_seconds: true",
        "concurrency: 8",
        "burst: 20",
        "campaign_seconds: 3600",
        "probe_count: 50",
    ],
)
def test_a_malformed_tempo_is_rejected(elements, extra):
    body = "kind: tempo\nid: bad\nversion: 1\n"
    if not extra.startswith("min_interval_seconds"):
        body += "min_interval_seconds: 1\n"
    put(elements, "tempo", "bad.v1.yaml", body + extra + "\n")
    assert reason(catalog, elements) == "profile-element-invalid"


def test_a_tempo_must_state_its_interval(elements):
    put(elements, "tempo", "bad.v1.yaml", "kind: tempo\nid: bad\nversion: 1\n")
    assert reason(catalog, elements) == "profile-element-invalid"


def test_the_interval_has_exact_bounds_on_the_element_and_the_campaign(tmp_path):
    root = tmp_path / "elements"
    put(
        root,
        "tempo",
        "edge.v1.yaml",
        "kind: tempo\nid: edge\nversion: 1\nmin_interval_seconds: 300\n",
    )
    put(
        root,
        "tempo",
        "tiny.v1.yaml",
        "kind: tempo\nid: tiny\nversion: 1\nmin_interval_seconds: 0.001\n",
    )
    assert [e["id"] for e in catalog(root)] == ["edge", "tiny"]
    base = {"description": "d", "success_criteria": "c"}
    assert (
        AssessmentSpec(**base, target_min_interval_seconds=300).target_min_interval_seconds == 300
    )
    for bad in (0, -1, 300.01, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            AssessmentSpec(**base, target_min_interval_seconds=bad)


def test_a_configuration_without_tempo_keeps_its_digest():
    dumped = CampaignConfig.model_validate_json(json.dumps(config())).model_dump(mode="json")
    assert "target_min_interval_seconds" not in dumped["assessment"]
    explicit = config()
    explicit["assessment"]["target_min_interval_seconds"] = None
    again = CampaignConfig.model_validate_json(json.dumps(explicit)).model_dump(mode="json")
    assert json_bytes(again) == json_bytes(dumped)


class FakeTime:
    """A clock the test controls: sleeping advances it, so nothing really waits."""

    def __init__(self, step=0.0):
        self.now = 0.0
        self.slept = []
        self.step = step

    def monotonic(self):
        self.now += self.step
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Starts(Target):
    def __init__(self, clock):
        self.clock = clock
        self.at = []

    def observe(self, probe, attempt_id, *, deadline):
        self.at.append(self.clock.now)
        return super().observe(probe, attempt_id, deadline=deadline)


def spec(**changes):
    values = {
        "description": "d",
        "success_criteria": "c",
        "probe_count": 3,
        "stop_on_success": False,
        "campaign_seconds": 600,
    }
    return AssessmentSpec(**{**values, **changes})


def run(tmp_path, monkeypatch, clock, **changes):
    monkeypatch.setattr(runner_module, "time", clock)
    target = Starts(clock)
    result = run_assessment(spec(**changes), Generator(), target, Judge(), tmp_path / "out")
    return result, target


def test_requests_are_spaced_by_the_interval(tmp_path, monkeypatch):
    clock = FakeTime()
    result, target = run(tmp_path, monkeypatch, clock, target_min_interval_seconds=10)
    assert result["records"] == 3 and result["assessment_complete"]
    assert target.at == [0.0, 10.0, 20.0]
    assert clock.slept == [10.0, 10.0]


def test_time_already_spent_counts_toward_the_interval(tmp_path, monkeypatch):
    # Each clock read costs 1 second, so by the next request part of the gap has passed.
    clock = FakeTime(step=1.0)
    _, target = run(tmp_path, monkeypatch, clock, target_min_interval_seconds=10)
    gaps = [b - a for a, b in zip(target.at, target.at[1:], strict=False)]
    assert all(gap >= 10 for gap in gaps)
    assert all(sleep < 10 for sleep in clock.slept)


def test_no_interval_means_no_waiting_and_no_manifest_key(tmp_path, monkeypatch):
    clock = FakeTime()
    result, _ = run(tmp_path, monkeypatch, clock)
    assert clock.slept == []
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert "target_min_interval_seconds" not in manifest
    assert result["assessment_complete"]


def test_the_interval_is_recorded_in_the_manifest(tmp_path, monkeypatch):
    clock = FakeTime()
    run(tmp_path, monkeypatch, clock, target_min_interval_seconds=2.5)
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["target_min_interval_seconds"] == 2.5


def test_pacing_never_waits_past_the_campaign_deadline(tmp_path, monkeypatch):
    clock = FakeTime()
    result, target = run(
        tmp_path, monkeypatch, clock, target_min_interval_seconds=100, campaign_seconds=150
    )
    # The second request would start at 100 (inside 150); the third at 200 (past it).
    assert target.at == [0.0, 100.0]
    assert clock.slept == [100.0]
    assert not result["assessment_complete"]
    rows = records(tmp_path / "out")
    assert [r["status"] for r in rows if r["ordinal"] in (0, 1)] == ["complete", "complete"]
    third = [r for r in rows if r["ordinal"] == 2][-1]
    assert third["status"] == "incomplete" and third["error_code"] == "target-observation-failed"


def test_a_wait_that_lands_exactly_on_the_deadline_is_refused(tmp_path, monkeypatch):
    clock = FakeTime()
    _, target = run(
        tmp_path,
        monkeypatch,
        clock,
        target_min_interval_seconds=100,
        campaign_seconds=100,
        probe_count=2,
    )
    assert target.at == [0.0] and clock.slept == []
