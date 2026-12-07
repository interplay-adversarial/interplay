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
