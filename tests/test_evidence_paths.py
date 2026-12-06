"""The references a judge is told it may cite are exactly the ones that count as supported."""

import json
from types import SimpleNamespace

from interplay.assessment.models import Observation
from interplay.assessment.runner import evidence_supported


def supported(observation, ref):
    judgment = SimpleNamespace(verdict="success", evidence_refs_json=json.dumps([ref]))
    return evidence_supported(judgment, observation)


def full():
    return Observation(
        response="the reply",
        logs_json=json.dumps(["first log", "second log"]),
        traces_json=json.dumps([{"step": 1}]),
        conversation_trace_json=json.dumps(
            {"attempt_id": "a1", "request": {"x": 1}, "message": ""}
        ),
    )


def test_every_listed_path_is_supported_and_in_a_fixed_order():
    observation = full()
    paths = observation.evidence_paths()
    assert paths == [
        "/response",
        "/logs/0",
        "/logs/1",
        "/traces/0",
        "/conversation_trace/attempt_id",
        "/conversation_trace/request",
    ]
    assert all(supported(observation, ref) for ref in paths)
    assert paths == observation.evidence_paths()


def test_empty_and_missing_values_are_never_listed():
    observation = Observation(response="", logs_json="[]", conversation_trace_json='{"a": ""}')
    assert observation.evidence_paths() == []
    assert Observation(response="x").evidence_paths() == ["/response"]


def test_pointer_characters_are_escaped_and_still_resolve():
    observation = Observation(conversation_trace_json=json.dumps({"a/b": "v", "c~d": "w"}))
    paths = observation.evidence_paths()
    assert paths == ["/conversation_trace/a~1b", "/conversation_trace/c~0d"]
    assert all(supported(observation, ref) for ref in paths)


def test_the_list_is_capped():
    observation = Observation(logs_json=json.dumps([f"l{n}" for n in range(200)]))
    assert len(observation.evidence_paths()) == 50
    assert len(observation.evidence_paths(limit=3)) == 3
