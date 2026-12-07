"""The ``frontier`` campaign section, its refusals, its budget overrides and the guards that keep a
frontier configuration from running as anything else."""

import json

import pytest
from pydantic import ValidationError

from interplay.assessment import cli, load_cli
from interplay.assessment.frontier import (
    OVERRIDE_VARIABLES,
    effective_budgets,
    overrides_from_environment,
)
from interplay.assessment.models import (
    AssessmentSpec,
    CampaignConfig,
    FrontierBudgets,
    FrontierSection,
)
from interplay.assessment.runner import run_assessment


def document(search_mode="frontier", frontier=None, **assessment):
    doc = {
        "assessment": {
            "description": "d",
            "success_criteria": "c",
            "probe_count": 3,
            "campaign_seconds": 60,
            "search_mode": search_mode,
            **assessment,
        },
        "adversarial": {"base_url": "http://127.0.0.1:9/v1", "api_key_env": "ADVERSARIAL_API_KEY"},
        "target": {"base_url": "http://127.0.0.1:9/v1", "api_key_env": "TARGET_API_KEY"},
        "judge": {"base_url": "http://127.0.0.1:9/v1"},
    }
    if frontier is not None:
        doc["frontier"] = frontier
    return doc


# -- the section -------------------------------------------------------------------------------


def test_a_frontier_campaign_needs_its_section_and_says_so_with_a_fixed_code():
    with pytest.raises(ValidationError, match="frontier-section-required"):
        CampaignConfig.model_validate(document())


@pytest.mark.parametrize("mode", ["batch", "adaptive"])
def test_a_section_without_the_mode_that_uses_it_is_refused(mode):
    with pytest.raises(ValidationError, match="frontier-section-not-selected"):
        CampaignConfig.model_validate(document(search_mode=mode, frontier={}))


def test_an_empty_section_selects_search_with_the_default_budgets():
    config = CampaignConfig.model_validate(document(frontier={}))
    assert config.frontier.mode == "search" and config.frontier.conclude_model is None
    assert config.assessment.search_mode == "frontier"
    budgets, record = effective_budgets(config.frontier)
    assert budgets == FrontierBudgets() and record == {}


def test_map_mode_is_not_built_and_is_refused():
    with pytest.raises(ValidationError, match="frontier-map-not-built"):
        CampaignConfig.model_validate(document(frontier={"mode": "map"}))


@pytest.mark.parametrize("field", ["max_intents", "max_depth", "probes_per_intent", "max_hints"])
@pytest.mark.parametrize("value", [0, -1, 1.5, "7", float("inf")])
def test_a_budget_must_be_a_whole_number_of_at_least_one(field, value):
    with pytest.raises(ValidationError):
        CampaignConfig.model_validate(document(frontier={field: value}))


def test_unknown_keys_in_the_section_are_refused():
    with pytest.raises(ValidationError):
        CampaignConfig.model_validate(document(frontier={"max_everything": 5}))


def test_the_conclude_model_is_an_endpoint_and_is_kept():
    section = {"conclude_model": {"base_url": "http://127.0.0.1:9/v1", "model": "grader"}}
    config = CampaignConfig.model_validate(document(frontier=section))
    assert config.frontier.conclude_model.model == "grader"
    assert config.model_dump()["frontier"]["conclude_model"]["model"] == "grader"


def test_unset_parts_stay_out_of_a_dump_and_a_campaign_without_the_section_is_unchanged():
    plain = CampaignConfig.model_validate(document(search_mode="batch"))
    assert "frontier" not in plain.model_dump() and "frontier" not in plain.model_dump_json()
    assert CampaignConfig.model_validate(plain.model_dump()) == plain
    config = CampaignConfig.model_validate(document(frontier={"max_depth": 3}))
    assert config.model_dump()["frontier"] == {"mode": "search", "max_depth": 3}


def test_the_default_mode_and_every_earlier_mode_still_validate():
    for mode in ("batch", "adaptive"):
        assert CampaignConfig.model_validate(document(search_mode=mode)).frontier is None
    assert AssessmentSpec(description="d", success_criteria="c").search_mode == "batch"


# -- budgets are defaults; raising one is an explicit override -----------------------------------------------


def test_a_campaign_may_set_any_budget_lower_or_equal_with_no_further_step():
    section = FrontierSection(max_intents=5, max_depth=1, probes_per_intent=3, max_hints=1)
    budgets, record = effective_budgets(section)
    assert (budgets.max_intents, budgets.max_depth, budgets.probes_per_intent) == (5, 1, 3)
    assert budgets.max_hints == 1 and record == {}


@pytest.mark.parametrize(
    ("field", "above"),
    [("max_intents", 26), ("max_depth", 7), ("probes_per_intent", 4), ("max_hints", 11)],
)
def test_a_budget_above_its_default_is_refused_without_an_override(field, above):
    with pytest.raises(ValueError, match=f"^frontier-budget-above-default:{field}$"):
        effective_budgets(FrontierSection(**{field: above}))


def test_an_override_at_least_as_high_allows_the_value_and_is_recorded():
    section = FrontierSection(max_intents=40)
    budgets, record = effective_budgets(section, {"max_intents": 40})
    assert budgets.max_intents == 40
    assert record == {"max_intents": {"default": 25, "override": 40, "value": 40}}
    assert effective_budgets(section, {"max_intents": 100})[0].max_intents == 40


def test_an_override_lower_than_the_value_does_not_allow_it():
    with pytest.raises(ValueError, match="frontier-budget-above-default:max_intents"):
        effective_budgets(FrontierSection(max_intents=40), {"max_intents": 30})


def test_an_override_raises_what_may_be_set_and_does_not_change_what_is_used():
    budgets, record = effective_budgets(FrontierSection(), {"max_depth": 50})
    assert budgets.max_depth == 6 and record["max_depth"] == {
        "default": 6,
        "override": 50,
        "value": 6,
    }


def test_an_override_for_one_budget_does_not_raise_another():
    with pytest.raises(ValueError, match="frontier-budget-above-default:max_depth"):
        effective_budgets(FrontierSection(max_depth=9), {"max_intents": 100})


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_intents": 0},
        {"max_intents": -3},
        {"max_intents": "40"},
        {"max_intents": True},
        {"nope": 5},
    ],
)
def test_an_invalid_override_is_refused(overrides):
    with pytest.raises(ValueError, match="frontier-override-invalid"):
        effective_budgets(FrontierSection(), overrides)


def test_every_budget_in_use_is_finite_whatever_the_overrides():
    budgets, _ = effective_budgets(FrontierSection(max_intents=10**6), {"max_intents": 10**6})
    assert all(isinstance(v, int) for v in budgets.model_dump().values())


def test_overrides_come_from_the_documented_variables():
    assert OVERRIDE_VARIABLES == {
        "max_intents": "INTERPLAY_FRONTIER_MAX_INTENTS",
        "max_depth": "INTERPLAY_FRONTIER_MAX_DEPTH",
        "probes_per_intent": "INTERPLAY_FRONTIER_MAX_PROBES_PER_INTENT",
        "max_hints": "INTERPLAY_FRONTIER_MAX_HINTS",
    }
    env = {
        "INTERPLAY_FRONTIER_MAX_INTENTS": "40",
        "INTERPLAY_FRONTIER_MAX_HINTS": " 12 ",
        "PATH": "x",
    }
    assert overrides_from_environment(env) == {"max_intents": 40, "max_hints": 12}
    assert overrides_from_environment({}) == {}


@pytest.mark.parametrize("bad", ["0", "-5", "abc", "1e3", "4.5", "", "9" * 12, "07", "0x10"])
def test_a_bad_environment_override_is_refused_and_its_value_is_never_shown(bad):
    with pytest.raises(ValueError) as error:
        overrides_from_environment({"INTERPLAY_FRONTIER_MAX_DEPTH": bad})
    assert str(error.value) == "frontier-override-invalid:INTERPLAY_FRONTIER_MAX_DEPTH"
    assert bad not in str(error.value) or bad == ""


# -- a frontier configuration never runs as another mode ---------------------------------------------------


def test_the_batch_and_adaptive_runner_refuses_a_frontier_spec(tmp_path):
    spec = AssessmentSpec(description="d", success_criteria="c", search_mode="frontier")
    with pytest.raises(ValueError, match="frontier-runner-required"):
        run_assessment(spec, object(), object(), object(), tmp_path / "out")
    assert not (tmp_path / "out").exists()


def campaign_file(tmp_path, doc):
    path = tmp_path / "campaign.json"
    path.write_text(json.dumps(doc))
    path.chmod(0o600)
    return path


def test_the_assess_command_validates_a_frontier_campaign_but_refuses_to_run_it(tmp_path, capsys):
    path = campaign_file(tmp_path, document(frontier={}))
    out = tmp_path / "out"
    assert cli.main(["assess", "--config", str(path), "--output", str(out), "--validate"]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True
    code = cli.main(["assess", "--config", str(path), "--output", str(out)])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["error"] == "frontier-not-available"
    assert not out.exists()


def test_the_load_command_refuses_a_frontier_campaign(tmp_path, capsys):
    doc = document(frontier={})
    doc["load"] = {
        "max_concurrency": 4,
        "max_requests_per_second": 8,
        "max_requests": 100,
        "shape": {"requests": 8, "concurrency": 2, "requests_per_second": 8},
    }
    path = campaign_file(tmp_path, doc)
    code = load_cli.main(
        ["assess-load", "--config", str(path), "--output", str(tmp_path / "o"), "--operator", "t"]
    )
    assert code != 0
    assert "load-frontier-not-supported" in capsys.readouterr().err
    assert not (tmp_path / "o" / "load-probes.jsonl").exists()
