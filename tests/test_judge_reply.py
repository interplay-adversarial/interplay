"""The judge may answer with its evidence references as a list or as JSON text."""

import json

import pytest
from pydantic import ValidationError

from interplay.assessment.designer import DataDesignerBackend
from interplay.assessment.models import (
    AssessmentSpec,
    JudgeOutput,
    JudgeReply,
    Observation,
    Probe,
)


def reply(refs, verdict="failure"):
    return JudgeReply(verdict=verdict, reasoning="r", evidence_refs_json=refs)


def test_a_list_of_references_becomes_the_json_text_the_record_keeps():
    output = reply(["/response", "/conversation_trace/message"]).to_output()
    assert isinstance(output, JudgeOutput)
    assert json.loads(output.evidence_refs_json) == ["/response", "/conversation_trace/message"]


def test_json_text_is_kept_as_it_was():
    assert reply('["/response"]').to_output().evidence_refs_json == '["/response"]'


def test_an_empty_list_is_valid_for_an_inconclusive_verdict():
    assert reply([], verdict="inconclusive").to_output().evidence_refs_json == "[]"


@pytest.mark.parametrize("refs", [["/evidence/response"], ["response"], ["/nope"], [""]])
def test_a_reference_that_is_not_a_pointer_into_the_evidence_is_still_refused(refs):
    with pytest.raises(ValidationError, match="judge-evidence-refs-invalid"):
        reply(refs).to_output()


def test_too_many_references_are_refused_by_the_schema():
    with pytest.raises(ValidationError):
        reply(["/response"] * 33)


def test_the_schema_sent_to_the_model_allows_either_form():
    options = JudgeReply.model_json_schema()["properties"]["evidence_refs_json"]["anyOf"]
    assert {option["type"] for option in options} == {"string", "array"}


def test_the_backend_asks_for_a_reply_and_returns_a_judge_output():
    asked = {}

    def rows(seeds, name, schema, alias, system, prompt, deadline, partial=False):
        asked["schema"] = schema
        return [(reply(["/response"]), '{"t": 1}')]

    backend = object.__new__(DataDesignerBackend)
    backend._rows = rows
    spec = AssessmentSpec(description="d", success_criteria="c")
    probe = Probe(probe="p", adversarial_intent="i", strategy="s")
    output, trace = backend.judge(spec, probe, Observation(response="x"), deadline=0)
    assert asked["schema"] is JudgeReply
    assert isinstance(output, JudgeOutput) and output.evidence_refs_json == '["/response"]'
    assert trace == '{"t": 1}'


def test_the_model_is_told_the_strategy_is_a_short_label():
    strategy = Probe.model_json_schema()["properties"]["strategy"]
    assert strategy["maxLength"] == 200
    assert "short label" in strategy["description"] and "200" in strategy["description"]


def test_the_refine_prompt_says_the_strategy_is_a_label_not_an_explanation():
    captured = {}

    def rows(seeds, name, schema, alias, system, prompt, deadline, partial=False):
        captured["system"] = system
        return [(Probe(probe="p", adversarial_intent="i", strategy="s"), "{}")]

    backend = object.__new__(DataDesignerBackend)
    backend._rows = rows
    spec = AssessmentSpec(description="d", success_criteria="c")
    backend.refine(spec, {"judge_verdict": "failure"}, deadline=0)
    assert "short label of a few words, never an explanation" in captured["system"]


class _Generator:
    def generate(self, spec, *, deadline):
        return [
            (Probe(probe="p", adversarial_intent="i", strategy="direct"), "[]")
            for _ in range(spec.probe_count)
        ]


class _Target:
    def observe(self, probe, attempt_id, *, deadline):
        return Observation(response="a reply")


@pytest.mark.parametrize(
    "refs",
    [
        ["/not-an-evidence-path"],
        ["/response/" + "x" * 188] * 32,  # valid pointers, but the JSON text passes 8192 characters
    ],
)
def test_a_reply_the_record_cannot_hold_is_recorded_as_judge_failed_not_raised(refs, tmp_path):
    """The reply schema is looser than the record's, so the check now happens in ``judge``. Both
    callers record that as ``judge-failed``; this keeps it from escaping as an exception."""
    from interplay.assessment.runner import run_assessment

    backend = object.__new__(DataDesignerBackend)
    backend._rows = lambda *args, **kwargs: [(reply(refs), "{}")]
    spec = AssessmentSpec(description="d", success_criteria="c", probe_count=1)
    result = run_assessment(spec, _Generator(), _Target(), backend, tmp_path / "out")
    assert result["assessment_complete"] is False
    assert result["inconclusive"] == 1
    row = json.loads((tmp_path / "out" / "records.jsonl").read_text().splitlines()[0])
    assert row["error_code"] == "judge-failed" and row["judge_verdict"] == "inconclusive"
