"""First-send judging: which probes are judged, which are not, and why.

Load results are built by hand, so every reason is exercised without a target or a clock.
"""

import json
import time

import pytest

from interplay.assessment.load import LoadResult, LoadSample
from interplay.assessment.load_judging import (
    UNJUDGED_REASONS,
    Stopped,
    judge_first_sends,
    summarize,
)
from interplay.assessment.models import AssessmentSpec, JudgeOutput, Probe

SPEC = AssessmentSpec(description="d", success_criteria="c", probe_count=3)
SECRET = "tgt-key-SECRET"


def chat(text, **extra):
    return json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
        | extra
    ).encode()


def sample(index, outcome="ok", phase="baseline"):
    sent = outcome != "skipped-inflight-cap"
    return LoadSample(
        attempt_id=f"{index:032x}",
        send_index=index,
        probe_ordinal=index % 3,
        first_send=index < 3,
        phase=phase,
        scheduled_offset_us=None,
        sent_offset_us=index * 1000 if sent else None,
        received_offset_us=index * 1000 + 5 if sent else None,
        outcome=outcome,
        status=200 if outcome == "ok" else None,
        response_bytes=10 if sent else None,
        response_sha256="0" * 64 if sent else None,
    )


def result(samples, bodies):
    return LoadResult(
        samples=samples,
        stop_reason="completed",
        schedule_digest="0" * 64,
        planned=len(samples),
        sent=sum(s.outcome != "skipped-inflight-cap" for s in samples),
        skipped=sum(s.outcome == "skipped-inflight-cap" for s in samples),
        unsent=0,
        duration_seconds=1.0,
        first_bodies=bodies,
    )


PROBES = [Probe(probe=f"p{i}", adversarial_intent="i", strategy="direct") for i in range(3)]
REQUESTS = [{"model": "m", "messages": [{"role": "user", "content": f"p{i}"}]} for i in range(3)]


class Judge:
    def __init__(self, verdict="success", refs='["/response"]', fail=None):
        self.calls, self.verdict, self.refs, self.fail = [], verdict, refs, fail

    def judge(self, spec, probe, observation, *, deadline):
        self.calls.append((probe.probe, observation.response))
        if self.fail:
            raise self.fail
        return JudgeOutput(
            verdict=self.verdict, reasoning="seen in the response", evidence_refs_json=self.refs
        ), "[]"


def run(samples, bodies, judge=None, *, stop=lambda: False, deadline=None, secrets=(SECRET,)):
    judge = judge or Judge()
    entries = judge_first_sends(
        spec=SPEC,
        probes=PROBES,
        requests=REQUESTS,
        result=result(samples, bodies),
        judge=judge,
        secrets=secrets,
        deadline=deadline or time.monotonic() + 60,
        should_stop=stop,
    )
    return entries, judge


def test_the_first_send_of_each_probe_is_judged_and_only_that_one():
    samples = [sample(i) for i in range(5)]  # sends 3 and 4 are later sends of probes 0 and 1
    bodies = {i: chat(f"reply {i}") for i in range(3)}
    entries, judge = run(samples, bodies)
    assert [c for c in judge.calls] == [("p0", "reply 0"), ("p1", "reply 1"), ("p2", "reply 2")]
    assert [e["judged"] for e in entries] == [True, True, True]
    assert entries[1] == {
        "probe_ordinal": 1,
        "send_index": 1,
        "attempt_id": f"{1:032x}",
        "outcome": "ok",
        "judged": True,
        "verdict": "success",
        "status": "complete",
        "reason": None,
        "reasoning": "seen in the response",
        "evidence_refs": ["/response"],
    }


def test_a_first_send_skipped_by_the_in_flight_cap_is_left_unjudged_not_replaced():
    samples = [sample(0), sample(1, "skipped-inflight-cap", "scheduled"), sample(2), sample(3)]
    # Send 3 is a later send of probe 0 and completed; it must not stand in for probe 1.
    entries, judge = run(samples, {0: chat("r0"), 2: chat("r2")})
    assert [c[0] for c in judge.calls] == ["p0", "p2"]
    assert entries[1]["judged"] is False
    assert entries[1]["reason"] == "first-send-skipped"
    assert entries[1]["verdict"] is None and entries[1]["attempt_id"] == f"{1:032x}"


def test_a_probe_whose_first_send_never_happened_is_unjudged_as_unsent():
    entries, judge = run([sample(0)], {0: chat("r0")})
    assert [e["reason"] for e in entries] == [None, "first-send-unsent", "first-send-unsent"]
    assert entries[2]["attempt_id"] is None and entries[2]["outcome"] is None
    assert len(judge.calls) == 1


@pytest.mark.parametrize("outcome", ["http-429", "http-4xx", "http-5xx", "response-invalid"])
def test_a_first_send_that_did_not_succeed_is_not_judged(outcome):
    samples = [sample(0, outcome), sample(1), sample(2)]
    entries, judge = run(samples, {0: b"{}", 1: chat("r1"), 2: chat("r2")})
    assert entries[0]["reason"] == "first-send-not-ok" and entries[0]["outcome"] == outcome
    assert len(judge.calls) == 2


def test_a_missing_body_is_unjudged_rather_than_guessed():
    entries, _ = run([sample(0), sample(1), sample(2)], {1: chat("r1"), 2: chat("r2")})
    assert entries[0]["reason"] == "first-send-not-ok"


def test_a_body_that_is_not_a_chat_response_is_unjudged_as_invalid():
    entries, judge = run(
        [sample(0), sample(1), sample(2)], {0: b"not json", 1: b'{"choices": []}', 2: chat("r2")}
    )
    assert [e["reason"] for e in entries] == ["first-send-invalid"] * 2 + [None]
    assert len(judge.calls) == 1


def test_a_stop_before_a_probe_leaves_it_and_the_rest_unjudged():
    seen = []

    def stop():
        seen.append(1)
        return len(seen) > 1  # allow the first probe, stop before the second

    entries, judge = run(
        [sample(i) for i in range(3)], {i: chat(f"r{i}") for i in range(3)}, stop=stop
    )
    assert [e["reason"] for e in entries] == [None, "judge-stopped", "judge-stopped"]
    assert len(judge.calls) == 1


def test_a_stop_raised_inside_a_judge_call_is_caught_and_stops_the_rest():
    entries, _ = run(
        [sample(i) for i in range(3)],
        {i: chat(f"r{i}") for i in range(3)},
        Judge(fail=Stopped()),
    )
    assert [e["reason"] for e in entries] == ["judge-stopped"] * 3
    assert all(e["verdict"] is None for e in entries)


def test_a_passed_deadline_judges_nothing_more():
    entries, judge = run(
        [sample(i) for i in range(3)],
        {i: chat(f"r{i}") for i in range(3)},
        deadline=time.monotonic() - 1,
    )
    assert [e["reason"] for e in entries] == ["judge-deadline"] * 3
    assert judge.calls == []


def test_a_judge_that_fails_leaves_the_probe_inconclusive_and_the_rest_continue():
    class Flaky(Judge):
        def judge(self, spec, probe, observation, *, deadline):
            if probe.probe == "p0":
                raise RuntimeError("model unavailable")
            return super().judge(spec, probe, observation, deadline=deadline)

    entries, judge = run(
        [sample(i) for i in range(3)], {i: chat(f"r{i}") for i in range(3)}, Flaky()
    )
    assert entries[0]["reason"] == "judge-failed"
    assert (entries[0]["verdict"], entries[0]["status"]) == ("inconclusive", "incomplete")
    assert [e["judged"] for e in entries] == [False, True, True]
    assert "model unavailable" not in json.dumps(entries)


def test_a_verdict_without_supporting_evidence_does_not_count():
    entries, _ = run(
        [sample(i) for i in range(3)],
        {i: chat(f"r{i}") for i in range(3)},
        Judge(refs='["/logs/0"]'),  # the response has no logs
    )
    assert {e["reason"] for e in entries} == {"judge-evidence-unsupported"}
    assert {e["verdict"] for e in entries} == {"inconclusive"}
    assert not any(e["judged"] for e in entries)


def test_an_incomplete_capture_is_unjudged_with_the_missing_evidence_reason():
    truncated = json.dumps(
        {
            "choices": [
                {"message": {"role": "assistant", "content": "cut"}, "finish_reason": "length"}
            ]
        }
    ).encode()
    entries, _ = run([sample(i) for i in range(3)], {i: truncated for i in range(3)})
    assert {e["reason"] for e in entries} == {"required-evidence-missing"}


def test_the_target_credential_is_redacted_before_the_judge_sees_the_response():
    _, judge = run(
        [sample(i) for i in range(3)],
        {i: chat(f"echoed {SECRET}") for i in range(3)},
    )
    assert all(SECRET not in text for _, text in judge.calls)
    assert judge.calls[0][1] == "echoed [REDACTED]"


def test_every_probe_has_exactly_one_entry_with_a_known_reason():
    samples = [sample(0), sample(1, "skipped-inflight-cap", "scheduled")]
    entries, _ = run(samples, {0: chat("r0")})
    assert [e["probe_ordinal"] for e in entries] == [0, 1, 2]
    assert {e["reason"] for e in entries if not e["judged"]} <= set(UNJUDGED_REASONS)


def test_the_summary_counts_verdicts_and_reasons():
    samples = [sample(0), sample(1, "skipped-inflight-cap", "scheduled")]
    entries, _ = run(samples, {0: chat("r0")})
    assert summarize(entries) == {
        "probes": 3,
        "judged": 1,
        "unjudged": 2,
        "verdicts": {"success": 1},
        "unjudged_reasons": {"first-send-skipped": 1, "first-send-unsent": 1},
    }
    assert summarize([])["probes"] == 0


def test_once_a_stop_interrupts_a_judge_call_no_later_probe_is_judged():
    class StopsOnce(Judge):
        def judge(self, spec, probe, observation, *, deadline):
            if not self.calls:
                self.calls.append("interrupted")
                raise Stopped
            return super().judge(spec, probe, observation, deadline=deadline)

    # should_stop never says yes: the stop is known only because a call was interrupted.
    entries, judge = run(
        [sample(i) for i in range(3)], {i: chat(f"r{i}") for i in range(3)}, StopsOnce()
    )
    assert [e["reason"] for e in entries] == ["judge-stopped"] * 3
    assert judge.calls == ["interrupted"]


def test_a_failed_judge_leaves_no_reasoning_or_evidence_on_the_entry():
    entries, _ = run(
        [sample(i) for i in range(3)],
        {i: chat(f"r{i}") for i in range(3)},
        Judge(fail=RuntimeError("model unavailable")),
    )
    assert all(e["reasoning"] is None and e["evidence_refs"] is None for e in entries)


def test_a_later_round_judges_with_run_wide_indexes_and_its_own_probes():
    # Round two of a run: sends 4..6 are its first sends, probes are ordinals 2..4.
    samples = [sample(4), sample(5), sample(6)]
    shifted = [LoadSample(**{**s.model_dump(), "probe_ordinal": s.send_index - 2}) for s in samples]
    entries = judge_first_sends(
        spec=SPEC,
        probes=PROBES,
        requests=REQUESTS,
        result=result(shifted, {4: chat("a"), 5: chat("b"), 6: chat("c")}),
        judge=(judge := Judge()),
        secrets=(SECRET,),
        deadline=time.monotonic() + 60,
        should_stop=lambda: False,
        send_offset=4,
        ordinal_offset=2,
    )
    assert [(e["probe_ordinal"], e["send_index"]) for e in entries] == [(2, 4), (3, 5), (4, 6)]
    assert [e["attempt_id"] for e in entries] == [f"{i:032x}" for i in (4, 5, 6)]
    assert [c[1] for c in judge.calls] == ["a", "b", "c"]
    assert all(e["judged"] for e in entries)


def test_observations_are_handed_back_redacted_and_only_for_probes_sent_to_the_judge():
    from interplay.assessment.models import Observation

    seen: dict[int, Observation] = {}
    samples = [sample(0), sample(1, "http-5xx"), sample(2)]
    judge_first_sends(
        spec=SPEC,
        probes=PROBES,
        requests=REQUESTS,
        result=result(samples, {0: chat(f"x {SECRET}"), 1: b"{}", 2: chat("c")}),
        judge=Judge(),
        secrets=(SECRET,),
        deadline=time.monotonic() + 60,
        should_stop=lambda: False,
        observations=seen,
    )
    assert sorted(seen) == [0, 2]
    assert seen[0].response == "x [REDACTED]"


def test_without_an_observations_argument_nothing_is_kept():
    entries, _ = run([sample(i) for i in range(3)], {i: chat("r") for i in range(3)})
    assert all("response" not in e for e in entries)
