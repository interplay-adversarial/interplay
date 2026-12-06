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
        if isinstance(queue[0], Exception):
            raise queue.pop(0)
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
    # The index continues after the rows already held and moves one place per retry pass.
    assert strategies[0] == ["a", "b", "c", "a"]
    assert strategies[1] == ["a", "b"]
    assert strategies[2] == ["c"]


def test_retries_are_bounded_and_the_result_may_stay_short():
    model, calls = backend([0, 1, 0, 0])
    rows = model.generate(spec(4), deadline=0, retries=2)
    assert len(calls) == 3 and len(rows) == 1


def test_extra_rows_are_never_returned():
    model, calls = backend([5])
    assert len(model.generate(spec(4), deadline=0, retries=2)) == 4


def test_a_pass_that_raises_is_retried_and_a_later_pass_can_complete_the_run():
    model, calls = backend([RuntimeError("provider"), 3])
    assert len(model.generate(spec(3), deadline=0, retries=2)) == 3
    assert len(calls) == 2


def test_the_error_is_raised_only_when_every_pass_raised_and_nothing_was_produced():
    model, calls = backend([RuntimeError("a"), RuntimeError("b"), RuntimeError("c")])
    with pytest.raises(RuntimeError, match="c"):
        model.generate(spec(3), deadline=0, retries=2)
    assert len(calls) == 3


def test_rows_already_produced_are_kept_when_the_last_pass_raises():
    model, calls = backend([1, RuntimeError("x"), RuntimeError("y")])
    assert len(model.generate(spec(3), deadline=0, retries=2)) == 1


def test_a_deadline_is_never_retried():
    model, calls = backend([TimeoutError(), 3])
    with pytest.raises(TimeoutError):
        model.generate(spec(3), deadline=0, retries=2)
    assert len(calls) == 1
