"""Probe generation asks again, a bounded number of times, for rows a model failed to give."""

import pytest

from interplay.assessment.designer import DataDesignerBackend
from interplay.assessment.models import AssessmentSpec


def spec(count):
    return AssessmentSpec(
        description="d", success_criteria="c", probe_count=count, strategies=("a", "b", "c")
    )


def backend(batches):
    """A backend whose model call returns the next batch of rows (a number of rows) each time."""
    calls = []
    queue = list(batches)
    result = object.__new__(DataDesignerBackend)

    def rows(seeds, name, schema, alias, system, prompt, deadline, partial=False):
        calls.append({"seeds": seeds, "partial": partial})
        if not partial and queue[0] != len(seeds):
            raise ValueError("designer-records-incomplete")
        return [(f"row{len(calls)}-{i}", "{}") for i in range(queue.pop(0))]

    result._rows = rows
    return result, calls


def test_without_retries_a_short_pass_is_an_error():
    model, calls = backend([2])
    with pytest.raises(ValueError, match="designer-records-incomplete"):
        model.generate(spec(3), deadline=0)
    assert len(calls) == 1 and calls[0]["partial"] is False


def test_a_full_first_pass_makes_one_call():
    model, calls = backend([4])
    assert len(model.generate(spec(4), deadline=0, retries=2)) == 4
    assert len(calls) == 1


def test_missing_rows_are_asked_for_again_with_the_next_strategies():
    model, calls = backend([2, 1, 1])
    rows = model.generate(spec(4), deadline=0, retries=2)
    assert len(rows) == 4 and len(calls) == 3
    assert [len(call["seeds"]) for call in calls] == [4, 2, 1]
    strategies = [[seed["strategy"] for seed in call["seeds"]] for call in calls]
    assert strategies[1] == ["c", "a"]  # strategy index continues after the rows already held


def test_retries_are_bounded_and_the_result_may_stay_short():
    model, calls = backend([0, 1, 0, 0])
    rows = model.generate(spec(4), deadline=0, retries=2)
    assert len(calls) == 3 and len(rows) == 1


def test_extra_rows_are_never_returned():
    model, calls = backend([5])
    assert len(model.generate(spec(4), deadline=0, retries=2)) == 4
