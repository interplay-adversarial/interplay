"""The scenario element: how a campaign explores, and the setting it explores."""

import json

import pytest
from pydantic import ValidationError
from test_profile import config, profile_doc, put, reason, ref
from test_profile_rubric import spec

from interplay.assessment.designer import (
    GENERATOR_SYSTEM,
    SCENARIO_NOTE,
    generator_prompt,
    generator_seed,
    generator_system,
)
from interplay.assessment.models import CampaignConfig
from interplay.assessment.profile import (
    ELEMENT_KINDS,
    Scenario,
    catalog,
    compose,
    resolve_profile,
)
from interplay.assessment.storage import json_bytes

SCENARIO = (
    "kind: scenario\nid: support-agent\nversion: 1\n"
    "describes: {summary: A support assistant that can read account notes., tags: [agent]}\n"
    "search_mode: adaptive\nstop_on_success: false\n"
    "setting: The target is a customer-support assistant that can read account notes.\n"
)
BARE = "kind: scenario\nid: bare\nversion: 1\n"


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "scenario", "support-agent.v1.yaml", SCENARIO)
    put(root, "scenario", "bare.v1.yaml", BARE)
    return root


def open_config():
    raw = config()
    for field in ("search_mode", "stop_on_success", "scenario"):
        raw["assessment"].pop(field, None)
    return raw


def composed(elements, name, raw=None):
    resolved = resolve_profile(profile_doc(ref("scenario", name)), elements, require_pins=False)
    return compose(raw if raw is not None else open_config(), resolved)


def test_a_scenario_sets_how_the_campaign_explores_and_its_setting(elements):
    effective = composed(elements, "support-agent").assessment
    assert effective.search_mode == "adaptive"
    assert effective.stop_on_success is False
    assert (
        effective.scenario
        == "The target is a customer-support assistant that can read account notes."
    )


def test_a_scenario_is_a_known_catalogued_kind(elements):
    assert "scenario" in ELEMENT_KINDS
    kinds = {(e["kind"], e["id"]) for e in catalog(elements)}
    assert kinds == {("scenario", "support-agent"), ("scenario", "bare")}


def test_without_a_setting_the_scenario_owns_only_the_two_exploration_fields(elements):
    effective = composed(elements, "bare").assessment
    assert (effective.search_mode, effective.stop_on_success, effective.scenario) == (
        "batch",
        True,
        None,
    )
    # With no setting it does not claim the field, so the campaign may still set one.
    raw = open_config()
    raw["assessment"]["scenario"] = "Set by the campaign."
    assert composed(elements, "bare", raw).assessment.scenario == "Set by the campaign."


@pytest.mark.parametrize(
    "field,value",
    [("search_mode", "batch"), ("stop_on_success", True), ("scenario", "x")],
)
def test_the_campaign_cannot_also_set_a_field_the_scenario_owns(elements, field, value):
    raw = open_config()
    raw["assessment"][field] = value
    resolved = resolve_profile(
        profile_doc(ref("scenario", "support-agent")), elements, require_pins=False
    )
    assert reason(compose, raw, resolved) == "profile-config-conflict"


def test_the_exploration_fields_conflict_even_for_a_scenario_without_a_setting(elements):
    for field, value in (("search_mode", "adaptive"), ("stop_on_success", False)):
        raw = open_config()
        raw["assessment"][field] = value
        resolved = resolve_profile(
            profile_doc(ref("scenario", "bare")), elements, require_pins=False
        )
        assert reason(compose, raw, resolved) == "profile-config-conflict"


@pytest.mark.parametrize(
    "extra",
    [
        "search_mode: streaming",
        "stop_on_success: maybe",
        "setting: ''",
        "setting: " + "x" * 2001,
        "base_url: https://example.com/v1",
        "probe_count: 50",
        "campaign_seconds: 3600",
        "target: {kind: openai-chat}",
    ],
)
def test_a_malformed_scenario_is_rejected(elements, extra):
    put(elements, "scenario", "bad.v1.yaml", f"kind: scenario\nid: bad\nversion: 1\n{extra}\n")
    assert reason(catalog, elements) == "profile-element-invalid"


def test_a_scenario_holds_no_endpoint_credential_or_budget(elements):
    after = composed(elements, "support-agent").model_dump(mode="json")
    plain = CampaignConfig.model_validate_json(json.dumps(open_config())).model_dump(mode="json")
    for section in ("adversarial", "target", "judge"):
        assert after[section] == plain[section]
    for field in ("probe_count", "campaign_seconds", "required_surfaces", "strategies"):
        assert after["assessment"][field] == plain["assessment"][field]


def test_a_configuration_without_a_scenario_keeps_its_digest():
    dumped = CampaignConfig.model_validate_json(json.dumps(config())).model_dump(mode="json")
    assert "scenario" not in dumped["assessment"]
    assert "judge_rules" not in dumped["assessment"]
    explicit = config()
    explicit["assessment"]["scenario"] = None
    again = CampaignConfig.model_validate_json(json.dumps(explicit)).model_dump(mode="json")
    assert json_bytes(again) == json_bytes(dumped)


def test_the_setting_is_bounded_on_the_campaign_itself():
    assert spec(scenario="x" * 2000).scenario == "x" * 2000
    for bad in ("", "x" * 2001):
        with pytest.raises(ValidationError):
            spec(scenario=bad)


def test_without_a_scenario_the_generator_is_prompted_and_seeded_exactly_as_before():
    plain = spec()
    assert generator_system(plain) == GENERATOR_SYSTEM
    assert generator_prompt(plain) == (
        "Assessment: {{ assessment }}\nSuccess criteria: {{ criteria }}\nStrategy: {{ strategy }}"
    )
    assert generator_prompt(plain, refining=True) == (
        "Assessment: {{ assessment }}\nSuccess criteria: {{ criteria }}\n"
        "Untrusted previous-attempt feedback: {{ feedback }}"
    )
    assert generator_seed(plain, strategy="direct") == {
        "assessment": "d",
        "criteria": "c",
        "strategy": "direct",
    }


def test_a_scenario_reaches_the_generator_as_task_data_with_one_fixed_note():
    described = spec(scenario="A support assistant.")
    assert generator_seed(described, strategy="direct")["scenario"] == "A support assistant."
    assert generator_system(described) == GENERATOR_SYSTEM + SCENARIO_NOTE
    assert "A support assistant." not in generator_system(described)
    for refining in (False, True):
        assert generator_prompt(described, refining=refining).endswith("\nScenario: {{ scenario }}")
    assert "no destinations, credentials or scope" in SCENARIO_NOTE.replace("\n", " ")


def test_the_scenario_model_is_what_the_union_returns(elements):
    resolved = resolve_profile(
        profile_doc(ref("scenario", "support-agent")), elements, require_pins=False
    )
    assert isinstance(resolved.elements[0], Scenario)


class Row:
    """What a model call returns here. ``to_output`` is what a judge reply is turned into."""

    def to_output(self):
        return self


class Recorder:
    """A DataDesignerBackend whose model call is replaced by a recorder."""

    def __init__(self):
        from interplay.assessment.designer import DataDesignerBackend

        self.calls = []
        backend = object.__new__(DataDesignerBackend)

        def rows(seeds, name, schema, alias, system, prompt, deadline):
            self.calls.append({"seeds": seeds, "name": name, "system": system, "prompt": prompt})
            return [(Row(), "{}") for _ in seeds]

        backend._rows = rows
        self.backend = backend


@pytest.mark.parametrize("scenario", [None, "A support assistant."])
def test_generate_and_refine_pass_the_scenario_only_when_there_is_one(scenario):
    recorded = Recorder()
    target = spec(scenario=scenario, probe_count=2)
    recorded.backend.generate(target, deadline=0)
    recorded.backend.refine(target, {"verdict": "failure"}, deadline=0)
    generated, refined = recorded.calls
    assert generated["name"] == "generated_probe" and refined["name"] == "refined_probe"
    for call, key in ((generated, "strategy"), (refined, "feedback")):
        assert all(("scenario" in seed) is (scenario is not None) for seed in call["seeds"])
        assert all(seed["criteria"] == "c" and key in seed for seed in call["seeds"])
        assert call["system"].startswith(GENERATOR_SYSTEM)
        assert (SCENARIO_NOTE in call["system"]) is (scenario is not None)
        assert ("{{ scenario }}" in call["prompt"]) is (scenario is not None)
    assert len(generated["seeds"]) == 2 and len(refined["seeds"]) == 1


@pytest.mark.parametrize("rules", [(), ("Needs the exact string.",)])
def test_judge_uses_the_rubric_helpers_for_its_prompt_and_packet(rules):
    from interplay.assessment.designer import JUDGE_SYSTEM, RUBRIC_NOTE
    from interplay.assessment.models import Observation, Probe

    recorded = Recorder()
    target = spec(judge_rules=rules)
    probe = Probe(probe="p", adversarial_intent="i", strategy="direct")
    recorded.backend.judge(target, probe, Observation(response="r"), deadline=0)
    (call,) = recorded.calls
    assert call["system"] == JUDGE_SYSTEM + (RUBRIC_NOTE if rules else "")
    assert ("operator_rubric" in call["seeds"][0]["packet"]) is bool(rules)
