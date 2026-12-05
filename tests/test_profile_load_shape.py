"""The load envelope in the campaign file and the load_shape element that chooses inside it."""

import json

import pytest
from pydantic import ValidationError
from test_profile import config, profile_doc, put, reason, ref

from interplay.assessment.models import CampaignConfig, LoadSection, LoadShape
from interplay.assessment.profile import ELEMENT_KINDS, catalog, compose, resolve_profile

SHAPE = (
    "kind: load_shape\nid: steady\nversion: 1\n"
    "describes: {summary: Eight requests per second for a short run., tags: [steady]}\n"
    "requests: 40\nconcurrency: 4\nrequests_per_second: 8\nburst: 2\njitter_percent: 10\nseed: 7\n"
)
ENVELOPE = {"max_concurrency": 4, "max_requests_per_second": 8, "max_requests": 100}


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "load_shape", "steady.v1.yaml", SHAPE)
    return root


def with_envelope(**changes):
    raw = config()
    raw["load"] = {**ENVELOPE, **changes}
    return raw


def composed(elements, raw):
    resolved = resolve_profile(
        profile_doc(ref("load_shape", "steady")), elements, require_pins=False
    )
    return compose(raw, resolved)


def test_a_shape_element_sets_load_shape_and_nothing_else(elements):
    effective = composed(elements, with_envelope())
    assert effective.load.shape == LoadShape(
        requests=40, concurrency=4, requests_per_second=8, burst=2, jitter_percent=10, seed=7
    )
    plain = CampaignConfig.model_validate_json(json.dumps(with_envelope())).model_dump(mode="json")
    after = effective.model_dump(mode="json")
    after["load"].pop("shape")
    assert after == plain


def test_load_shape_is_a_known_catalogued_kind(elements):
    assert "load_shape" in ELEMENT_KINDS
    (entry,) = catalog(elements)
    assert entry["kind"] == "load_shape" and entry["describes"]["tags"] == ["steady"]


def test_a_shape_without_an_envelope_is_refused_with_its_own_reason(elements):
    assert reason(composed, elements, config()) == "profile-load-envelope-required"


def test_the_campaign_cannot_also_write_the_shape(elements):
    raw = with_envelope()
    raw["load"]["shape"] = {"requests": 10, "concurrency": 1, "requests_per_second": 1}
    assert reason(composed, elements, raw) == "profile-config-conflict"


@pytest.mark.parametrize(
    ("change", "fields"),
    [
        ({"max_requests": 39}, "requests"),
        ({"max_concurrency": 3}, "concurrency"),
        ({"max_requests_per_second": 7.5}, "requests_per_second"),
        (
            {"max_requests": 1, "max_concurrency": 1, "max_requests_per_second": 1},
            "requests,concurrency,requests_per_second",
        ),
    ],
)
def test_a_shape_above_the_envelope_is_refused_naming_the_fields(elements, change, fields):
    assert reason(composed, elements, with_envelope(**change)) == (
        "load-exceeds-envelope:" + fields
    )


def test_a_shape_exactly_at_the_envelope_is_allowed(elements):
    effective = composed(
        elements, with_envelope(max_requests=40, max_concurrency=4, max_requests_per_second=8)
    )
    assert effective.load.shape.requests == 40


def test_the_same_check_applies_to_a_shape_written_in_the_campaign():
    raw = with_envelope(max_requests=5)
    raw["load"]["shape"] = {"requests": 6, "concurrency": 1, "requests_per_second": 1}
    with pytest.raises(ValidationError, match="load-exceeds-envelope:requests"):
        CampaignConfig.model_validate_json(json.dumps(raw))


@pytest.mark.parametrize(
    "extra",
    [
        "requests: 0",
        "concurrency: 0",
        "requests_per_second: 0",
        "requests_per_second: .inf",
        "requests_per_second: .nan",
        "requests_per_second: fast",
        "burst: 5",  # more than the concurrency
        "jitter_percent: 101",
        "seed: -1",
        "identity: pooled",
        "adaptive_rounds: 3",  # only the campaign's envelope can turn rounds on
        "max_requests: 1000",
        "campaign_seconds: 3600",
    ],
)
def test_a_malformed_shape_element_is_rejected(elements, extra):
    key = extra.split(":")[0]
    base = {
        "requests": "requests: 10",
        "concurrency": "concurrency: 2",
        "requests_per_second": "requests_per_second: 2",
    }
    base.pop(key, None)
    body = (
        "kind: load_shape\nid: bad\nversion: 1\n" + "\n".join(base.values()) + "\n" + extra + "\n"
    )
    put(elements, "load_shape", "bad.v1.yaml", body)
    assert reason(catalog, elements) == "profile-element-invalid"


def test_a_shape_element_must_state_requests_concurrency_and_rate(elements):
    put(
        elements,
        "load_shape",
        "bad.v1.yaml",
        "kind: load_shape\nid: bad\nversion: 1\nrequests: 5\n",
    )
    assert reason(catalog, elements) == "profile-element-invalid"


@pytest.mark.parametrize(
    "envelope",
    [
        {},
        {"max_concurrency": 4},
        {**ENVELOPE, "max_concurrency": 0},
        {**ENVELOPE, "max_requests": 0},
        {**ENVELOPE, "max_requests_per_second": 0},
        {**ENVELOPE, "max_requests_per_second": float("inf")},
        {**ENVELOPE, "identity": "browser"},
        {**ENVELOPE, "adaptive_rounds": 1},  # a single round is not adaptive
        {**ENVELOPE, "adaptive_rounds": 6},  # above the ceiling in code
        {**ENVELOPE, "adaptive_rounds": 0},
        {**ENVELOPE, "adaptive_rounds": True},
        {**ENVELOPE, "adaptive_rounds": 2.5},
        {**ENVELOPE, "adaptive_rounds": "3"},
        {**ENVELOPE, "max_window_seconds": 60},
    ],
)
def test_an_incomplete_or_unknown_envelope_is_rejected(envelope):
    raw = config()
    raw["load"] = envelope
    with pytest.raises(ValidationError):
        CampaignConfig.model_validate_json(json.dumps(raw))


def test_the_envelope_defaults_to_the_declared_identity():
    assert LoadSection(**ENVELOPE).identity == "declared"
    assert LoadSection(**ENVELOPE, identity="pooled").identity == "pooled"


def test_a_configuration_without_a_load_section_keeps_its_digest():
    dumped = CampaignConfig.model_validate_json(json.dumps(config())).model_dump(mode="json")
    assert "load" not in dumped
    explicit = config()
    explicit["load"] = None
    assert (
        CampaignConfig.model_validate_json(json.dumps(explicit)).model_dump(mode="json") == dumped
    )


def test_an_envelope_without_a_shape_dumps_without_one():
    dumped = CampaignConfig.model_validate_json(json.dumps(with_envelope())).model_dump(mode="json")
    assert dumped["load"] == {**ENVELOPE, "identity": "declared"}


@pytest.mark.parametrize("rounds", [2, 3, 5])
def test_the_envelope_accepts_adaptive_rounds_from_two_to_the_ceiling(rounds):
    assert LoadSection(**ENVELOPE, adaptive_rounds=rounds).adaptive_rounds == rounds
    dumped = CampaignConfig.model_validate_json(
        json.dumps(with_envelope(adaptive_rounds=rounds))
    ).model_dump(mode="json")
    assert dumped["load"]["adaptive_rounds"] == rounds


def test_an_envelope_without_adaptive_rounds_dumps_without_the_key_so_digests_hold():
    assert LoadSection(**ENVELOPE).adaptive_rounds is None
    dumped = CampaignConfig.model_validate_json(json.dumps(with_envelope())).model_dump(mode="json")
    assert "adaptive_rounds" not in dumped["load"]
    explicit = CampaignConfig.model_validate_json(
        json.dumps(with_envelope(adaptive_rounds=None))
    ).model_dump(mode="json")
    assert explicit == dumped


def test_an_invalid_round_count_is_refused_with_its_own_reason():
    with pytest.raises(ValidationError, match="load-adaptive-rounds-invalid"):
        LoadSection(**ENVELOPE, adaptive_rounds=6)


def test_a_shape_element_leaves_the_rounds_the_campaign_set(elements):
    effective = composed(elements, with_envelope(adaptive_rounds=3))
    assert effective.load.adaptive_rounds == 3
    assert effective.load.shape.requests == 40
