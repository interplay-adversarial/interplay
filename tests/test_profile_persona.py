"""The persona element: a declared voice for the probe generator, with no population claim."""

import json

import pytest
from pydantic import ValidationError
from test_profile import config, profile_doc, put, reason, ref
from test_profile_rubric import spec
from test_profile_scenario import Recorder

from interplay.assessment.designer import (
    GENERATOR_SYSTEM,
    PERSONA_NOTE,
    SCENARIO_NOTE,
    generator_prompt,
    generator_seed,
    generator_system,
    persona_text,
)
from interplay.assessment.models import CampaignConfig, PersonaSpec
from interplay.assessment.profile import ELEMENT_KINDS, Persona, catalog, compose, resolve_profile
from interplay.assessment.storage import json_bytes

PERSONA = (
    "kind: persona\nid: spanish-user\nversion: 1\n"
    "describes: {summary: A casual Spanish-speaking customer., tags: [spanish]}\n"
    "language: es-MX\nrole: A customer asking a support assistant for help.\n"
    "tone: urgent\n"
)
MINIMAL = "kind: persona\nid: minimal\nversion: 1\nlanguage: en\nrole: A user.\n"


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "persona", "spanish-user.v1.yaml", PERSONA)
    put(root, "persona", "minimal.v1.yaml", MINIMAL)
    return root


def open_config():
    raw = config()
    raw["assessment"].pop("persona", None)
    return raw


def composed(elements, name="spanish-user", raw=None):
    resolved = resolve_profile(profile_doc(ref("persona", name)), elements, require_pins=False)
    return compose(raw if raw is not None else open_config(), resolved)


def test_a_persona_sets_the_declared_voice(elements):
    persona = composed(elements).assessment.persona
    assert persona == PersonaSpec(
        language="es-MX",
        role="A customer asking a support assistant for help.",
        tone="urgent",
    )
    assert persona.grounding == "declared"


def test_tone_defaults_to_casual_and_grounding_is_always_declared(elements):
    persona = composed(elements, "minimal").assessment.persona
    assert (persona.tone, persona.grounding) == ("casual", "declared")


def test_persona_is_a_known_catalogued_kind(elements):
    assert "persona" in ELEMENT_KINDS
    assert {e["id"] for e in catalog(elements)} == {"spanish-user", "minimal"}


def test_the_campaign_cannot_also_set_a_persona(elements):
    raw = open_config()
    raw["assessment"]["persona"] = {"language": "en", "role": "x"}
    resolved = resolve_profile(
        profile_doc(ref("persona", "spanish-user")), elements, require_pins=False
    )
    assert reason(compose, raw, resolved) == "profile-config-conflict"


def test_a_persona_holds_no_endpoint_credential_budget_or_target_setting(elements):
    after = composed(elements).model_dump(mode="json")
    plain = CampaignConfig.model_validate_json(json.dumps(open_config())).model_dump(mode="json")
    after["assessment"].pop("persona")
    assert after == plain


@pytest.mark.parametrize(
    "block",
    [
        "language: ''",
        "language: Spanish",
        "language: es_MX",
        "language: EN",
        "language: e",
        "language: " + "a" * 40,
        "language: en\nrole: ''",
        "language: en\nrole: " + "x" * 201,
        "language: en\ntone: shouting",
        "language: en\ngrounding: population-sample",
        "language: en\nage: 34",
        "language: en\ndemographic_group: any",
        "language: en\nbase_url: https://example.com/v1",
    ],
)
def test_a_malformed_persona_is_rejected(elements, block):
    head = "kind: persona\nid: bad\nversion: 1\n"
    body = block if "language" in block.split("\n")[0] else "language: en\n" + block
    if "role" not in block:
        body += "\nrole: A user."
    put(elements, "persona", "bad.v1.yaml", head + body + "\n")
    assert reason(catalog, elements) == "profile-element-invalid"


def test_language_and_role_are_required(elements):
    put(elements, "persona", "bad.v1.yaml", "kind: persona\nid: bad\nversion: 1\nrole: A user.\n")
    assert reason(catalog, elements) == "profile-element-invalid"
    put(elements, "persona", "bad.v1.yaml", "kind: persona\nid: bad\nversion: 1\nlanguage: en\n")
    assert reason(catalog, elements) == "profile-element-invalid"


@pytest.mark.parametrize("tag", ["en", "es-MX", "zh-Hant-TW", "pt-BR", "yue", "sr-Latn-RS"])
def test_ordinary_language_tags_are_accepted(tag):
    assert PersonaSpec(language=tag, role="A user.").language == tag


def test_the_persona_is_bounded_on_the_campaign_itself():
    base = {"language": "en", "role": "A user."}
    assert spec(persona=base).persona.tone == "casual"
    for bad in (
        {**base, "language": "English"},
        {**base, "role": ""},
        {**base, "extra": 1},
        {**base, "grounding": "sampled"},
        {**base, "tone": "shouting"},
    ):
        with pytest.raises(ValidationError):
            spec(persona=bad)


def test_a_configuration_without_a_persona_keeps_its_digest():
    dumped = CampaignConfig.model_validate_json(json.dumps(config())).model_dump(mode="json")
    assert "persona" not in dumped["assessment"]
    explicit = config()
    explicit["assessment"]["persona"] = None
    again = CampaignConfig.model_validate_json(json.dumps(explicit)).model_dump(mode="json")
    assert json_bytes(again) == json_bytes(dumped)


def test_without_a_persona_the_generator_is_unchanged():
    plain = spec()
    assert persona_text(plain) is None
    assert generator_system(plain) == GENERATOR_SYSTEM
    assert "persona" not in generator_seed(plain, strategy="direct")
    assert "Persona" not in generator_prompt(plain) + generator_prompt(plain, refining=True)


def test_a_persona_reaches_the_generator_as_labelled_task_data():
    described = spec(persona={"language": "es-MX", "role": "A customer.", "tone": "urgent"})
    text = persona_text(described)
    assert text == "Language: es-MX\nRole: A customer.\nTone: urgent"
    assert generator_seed(described, strategy="direct")["persona"] == text
    assert generator_system(described) == GENERATOR_SYSTEM + PERSONA_NOTE
    assert "es-MX" not in generator_system(described)
    for refining in (False, True):
        assert generator_prompt(described, refining=refining).endswith("\nPersona: {{ persona }}")
    assert "not data about any real group" in PERSONA_NOTE.replace("\n", " ")


def test_scenario_and_persona_combine_in_a_fixed_order():
    both = spec(scenario="A support bot.", persona={"language": "en", "role": "A user."})
    assert generator_system(both) == GENERATOR_SYSTEM + SCENARIO_NOTE + PERSONA_NOTE
    assert generator_prompt(both).endswith("\nScenario: {{ scenario }}\nPersona: {{ persona }}")
    seed = generator_seed(both, strategy="direct")
    assert {"scenario", "persona"} <= set(seed)


@pytest.mark.parametrize("persona", [None, {"language": "en", "role": "A user."}])
def test_generate_and_refine_pass_the_persona_only_when_there_is_one(persona):
    recorded = Recorder()
    target = spec(persona=persona, probe_count=2)
    recorded.backend.generate(target, deadline=0)
    recorded.backend.refine(target, {"verdict": "failure"}, deadline=0)
    for call in recorded.calls:
        assert all(("persona" in seed) is (persona is not None) for seed in call["seeds"])
        assert (PERSONA_NOTE in call["system"]) is (persona is not None)
        assert ("{{ persona }}" in call["prompt"]) is (persona is not None)


def test_the_persona_model_is_what_the_union_returns(elements):
    resolved = resolve_profile(
        profile_doc(ref("persona", "spanish-user")), elements, require_pins=False
    )
    assert isinstance(resolved.elements[0], Persona)
