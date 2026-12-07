"""``explore-intent`` joins the selection reasons; records written before it stay readable."""

import json

import pytest
from pydantic import ValidationError

from interplay.assessment.models import AssessmentRecord
from interplay.assessment.storage import AssessmentStore, json_bytes, recover_assessment

CAMPAIGN = "0" * 32
A, B, C = "a" * 32, "b" * 32, "c" * 32


def record(attempt, ordinal, *, reason="explore-intent", parent=None, round_index=0, **extra):
    return AssessmentRecord(
        campaign_id=CAMPAIGN,
        attempt_id=attempt,
        ordinal=ordinal,
        round_index=round_index,
        parent_attempt_id=parent,
        selection_reason=reason,
        assessment_description="d",
        success_criteria="c",
        probe="p",
        adversarial_intent="i",
        strategy="s",
        created_at="2026-12-07T00:00:00+00:00",
        provenance_json="{}",
        **extra,
    )


def test_a_first_probe_of_an_intent_has_no_parent_and_round_zero():
    assert record(A, 0).selection_reason == "explore-intent"


def test_a_later_probe_of_the_intent_has_the_previous_one_as_parent_and_a_later_round():
    assert record(B, 1, parent=A, round_index=1).parent_attempt_id == A


@pytest.mark.parametrize(
    "fields",
    [
        {"round_index": 1},  # a root that claims a later round
        {"parent": A, "round_index": 0},  # a child that claims round zero
        {"feedback_json": json.dumps({"parent_attempt_id": A, "judge_verdict": "failure"})},
        {"parent": A, "round_index": 1, "feedback_json": "{}"},
    ],
)
def test_an_inconsistent_lineage_is_refused(fields):
    with pytest.raises(ValidationError, match="assessment-lineage-invalid"):
        record(B, 1, **fields)


def test_the_three_earlier_reasons_validate_as_they_did():
    record(A, 0, reason="batch-seed")
    record(A, 0, reason="initial-seed")
    feedback = json.dumps({"parent_attempt_id": A, "judge_verdict": "failure"})
    record(B, 1, reason="refine-previous", parent=A, round_index=1, feedback_json=feedback)
    with pytest.raises(ValidationError, match="assessment-lineage-invalid"):
        record(B, 1, reason="refine-previous", parent=A, round_index=1)  # still needs feedback
    with pytest.raises(ValidationError, match="assessment-lineage-invalid"):
        record(B, 1, reason="refine-previous")  # still needs a parent


def test_a_record_written_before_the_new_reason_dumps_and_reads_the_same(tmp_path):
    """No field was added, so the bytes of an existing record do not move."""
    old = record(A, 0, reason="batch-seed")
    dumped = json_bytes(old.model_dump(mode="json"))
    assert AssessmentRecord.model_validate_json(dumped) == old
    assert json.loads(dumped).keys() == AssessmentRecord.model_fields.keys()
    assert json.loads(dumped)["selection_reason"] == "batch-seed"


def journal(tmp_path, *records):
    out = tmp_path / "campaign"
    store = AssessmentStore(out)
    for item in records:
        store.stage(item)
    store.close()
    return out


def rows(out):
    return [json.loads(line) for line in (out / "records.jsonl").read_text().splitlines()]


def test_a_journal_of_a_frontier_run_recovers_with_two_intents_interleaved(tmp_path):
    out = journal(
        tmp_path,
        record(A, 0),
        record(B, 1, parent=A, round_index=1),
        record(C, 2),  # the first probe of a second intent
    )
    recover_assessment(out)
    got = rows(out)
    assert [r["attempt_id"] for r in got] == [A, B, C]
    assert [r["parent_attempt_id"] for r in got] == [None, A, None]
    assert {r["selection_reason"] for r in got} == {"explore-intent"}


@pytest.mark.parametrize(
    "child",
    [
        lambda: record(B, 1, parent="f" * 32, round_index=1),  # parent never written
        lambda: record(B, 1, parent=A, round_index=2),  # a round was skipped
    ],
)
def test_recovery_refuses_a_frontier_lineage_that_does_not_hold(tmp_path, child):
    out = journal(tmp_path, record(A, 0), child())
    with pytest.raises(ValueError, match="lineage-invalid"):
        recover_assessment(out)


def test_recovery_refuses_a_frontier_child_of_a_record_of_another_kind(tmp_path):
    out = journal(
        tmp_path, record(A, 0, reason="batch-seed"), record(B, 1, parent=A, round_index=1)
    )
    with pytest.raises(ValueError, match="lineage-invalid"):
        recover_assessment(out)


def test_recovery_still_accepts_an_adaptive_chain_and_refuses_a_broken_one(tmp_path):
    feedback = json.dumps({"parent_attempt_id": A, "judge_verdict": "failure"})
    ok = journal(
        tmp_path,
        record(A, 0, reason="initial-seed", status="complete", judge_verdict="failure"),
        record(B, 1, reason="refine-previous", parent=A, round_index=1, feedback_json=feedback),
    )
    recover_assessment(ok)
    assert [r["selection_reason"] for r in rows(ok)] == ["initial-seed", "refine-previous"]
