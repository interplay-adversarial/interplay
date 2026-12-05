"""Adaptive rounds: the budgets that span the run, the chain, and every way a run ends.

The round runner sends nothing. Every callable it is given here is a fake, the clock is a
list, and no model or network is involved.
"""

import json

import pytest

from interplay.assessment.load import DEFAULT_CEILINGS, Breaker, LoadResult, LoadSample
from interplay.assessment.load_rounds import (
    NO_FEEDBACK,
    REFINEMENT_FAILED,
    ROUNDS_COMPLETE,
    SUCCESS,
    chain_digest,
    round_sizes,
    run_rounds,
)
from interplay.assessment.models import LoadShape, Probe

SHAPE = LoadShape(requests=12, concurrency=2, requests_per_second=8, seed=7)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def probe(text):
    return Probe(probe=text, adversarial_intent="intent", strategy="direct")


class Rig:
    """Fakes for every callable of ``run_rounds``, recording what each was given."""

    def __init__(self, *, verdicts=("failure",), probe_count=6, rounds=3, shape=SHAPE, **options):
        self.clock = Clock()
        self.verdicts = verdicts
        self.probe_count, self.rounds, self.shape = probe_count, rounds, shape
        self.options = options
        self.sent, self.refined, self.generated, self.judged = [], [], [], []
        self.breakers = []
        self.fail_refine_at = options.pop("fail_refine_at", None)
        self.stop_at = options.pop("stop_at", None)  # a round index at which should_stop is true
        self.round_seconds = options.pop("round_seconds", 1.0)
        self.refine_error = options.pop("refine_error", RuntimeError("model down"))
        self.stop_on_success = options.pop("stop_on_success", False)
        self.load_stop = options.pop("load_stop", {})  # round index -> load stop reason
        self.unjudged = options.pop("unjudged", set())  # positions the judge leaves unjudged
        self.deadline = options.pop("deadline", 1000.0)
        self.skipped_first = options.pop("skipped_first", set())  # (round, position)

    # callables -------------------------------------------------------------
    def generate(self, count):
        self.generated.append(count)
        return [probe(f"seed {i}") for i in range(count)]

    def refine(self, feedback):
        if self.fail_refine_at is not None and len(self.refined) == self.fail_refine_at:
            raise self.refine_error
        self.refined.append(feedback)
        return probe(f"refined {len(self.refined)} from {feedback['probe']}")

    def request_for(self, item):
        return {"messages": [{"role": "user", "content": item.probe}]}

    def send(self, shape, requests, send_offset, ordinal_offset, breaker, window_seconds):
        index = len(self.sent)
        self.breakers.append(breaker)
        self.sent.append(
            {
                "shape": shape,
                "requests": requests,
                "send_offset": send_offset,
                "ordinal_offset": ordinal_offset,
                "window": window_seconds,
            }
        )
        self.clock.now += self.round_seconds
        samples = [
            LoadSample(
                attempt_id=f"{send_offset + i:032x}",
                send_index=send_offset + i,
                probe_ordinal=ordinal_offset + i % len(requests),
                first_send=i < len(requests),
                phase="scheduled",
                scheduled_offset_us=0,
                sent_offset_us=0,
                received_offset_us=1,
                outcome="ok",
                status=200,
                response_bytes=1,
                response_sha256="0" * 64,
            )
            for i in range(shape.requests)
        ]
        return LoadResult(
            samples=samples,
            stop_reason=self.load_stop.get(index, "completed"),
            schedule_digest=f"{index:064x}",
            planned=shape.requests,
            sent=shape.requests,
            skipped=0,
            unsent=0,
            duration_seconds=self.round_seconds,
        )

    def judge(self, probes, requests, result, send_offset, ordinal_offset, observed, deadline):
        round_index = len(self.sent) - 1
        self.judged.append((round_index, [p.probe for p in probes], deadline))
        entries = []
        for position, item in enumerate(probes):
            skipped = position in self.unjudged
            verdict = self.verdicts[(ordinal_offset + position) % len(self.verdicts)]
            entry = {
                "probe_ordinal": ordinal_offset + position,
                "send_index": send_offset + position,
                "attempt_id": f"{send_offset + position:032x}",
                "outcome": "ok",
                "judged": not skipped,
                "verdict": None if skipped else verdict,
                "status": "incomplete" if skipped else "complete",
                "reason": "first-send-not-ok" if skipped else None,
                "reasoning": None if skipped else f"saw {item.probe}",
                "evidence_refs": None if skipped else ["/response"],
            }
            entries.append(entry)
            if not skipped:
                from interplay.assessment.models import Observation

                observed[position] = Observation(response=f"reply to {item.probe}")
        return entries

    def should_stop(self):
        return self.stop_at is not None and len(self.sent) >= self.stop_at

    def run(self):
        return run_rounds(
            shape=self.shape,
            ceilings=DEFAULT_CEILINGS,
            probe_count=self.probe_count,
            rounds=self.rounds,
            stop_on_success=self.stop_on_success,
            window_seconds=600,
            generate=self.generate,
            refine=self.refine,
            request_for=self.request_for,
            send=self.send,
            judge=self.judge,
            should_stop=self.should_stop,
            deadline=self.deadline,
            clock=self.clock,
        )


# ------------------------------------------------------------------ the arithmetic


@pytest.mark.parametrize(
    ("probes", "rounds", "sizes"),
    [(6, 3, [2, 2, 2]), (10, 3, [4, 3, 3]), (50, 5, [10] * 5), (5, 5, [1] * 5), (7, 2, [4, 3])],
)
def test_probes_are_split_over_the_rounds_and_always_add_up(probes, rounds, sizes):
    assert round_sizes(probes, rounds) == sizes and sum(sizes) == probes


@pytest.mark.parametrize(("probes", "rounds"), [(3, 4), (4, 1), (4, 0)])
def test_a_split_with_too_few_probes_or_too_few_rounds_is_refused(probes, rounds):
    with pytest.raises(ValueError, match="load-adaptive-probes-too-few"):
        round_sizes(probes, rounds)


def test_each_round_gets_a_share_of_the_requests_and_the_shares_add_up_to_the_budget():
    rig = Rig(probe_count=10, rounds=3, shape=LoadShape(**{**SHAPE.model_dump(), "requests": 31}))
    rig.run()
    shares = [item["shape"].requests for item in rig.sent]
    assert sum(shares) == 31
    assert all(share >= size for share, size in zip(shares, [4, 3, 3], strict=True))


def test_a_round_never_gets_fewer_requests_than_it_has_probes():
    shape = LoadShape(**{**SHAPE.model_dump(), "requests": 7})
    rig = Rig(probe_count=7, rounds=4, shape=shape)
    rig.run()
    assert [item["shape"].requests for item in rig.sent] == [2, 2, 2, 1]


def test_the_seed_changes_each_round_so_the_jitter_is_not_repeated():
    rig = Rig()
    rig.run()
    assert [item["shape"].seed for item in rig.sent] == [7, 8, 9]


# ------------------------------------------------------------------ a full run


def test_every_round_sends_judges_and_feeds_the_next_and_the_run_completes():
    rig = Rig()
    outcome = rig.run()
    assert outcome.stop_reason == ROUNDS_COMPLETE == outcome.block["stop_reason"]
    assert rig.generated == [2]
    assert len(rig.refined) == 4  # rounds 1 and 2: two probes each
    assert [r["round"] for r in outcome.rounds] == [0, 1, 2]
    assert outcome.refine_calls == 4 == outcome.block["budget"]["refine_calls"]
    assert outcome.result.stop_reason == "completed"
    assert (outcome.result.planned, outcome.result.sent) == (12, 12)
    assert [s.send_index for s in outcome.result.samples] == list(range(12))
    assert len({s.attempt_id for s in outcome.result.samples}) == 12


def test_indexes_and_ordinals_are_run_wide_and_passed_to_each_round():
    rig = Rig()
    rig.run()
    assert [(i["send_offset"], i["ordinal_offset"]) for i in rig.sent] == [(0, 0), (4, 2), (8, 4)]


def test_one_breaker_spans_every_round():
    rig = Rig()
    rig.run()
    assert len({id(b) for b in rig.breakers}) == 1
    assert isinstance(rig.breakers[0], Breaker)


def test_every_judgment_carries_its_round_and_the_probes_are_recorded_with_their_parents():
    rig = Rig()
    outcome = rig.run()
    assert [e["round"] for e in outcome.entries] == [0, 0, 1, 1, 2, 2]
    rows = outcome.probes
    assert [r["probe_ordinal"] for r in rows] == list(range(6))
    assert [r["selection_reason"] for r in rows] == ["initial-seed"] * 2 + ["refine-previous"] * 4
    assert [r["parent_ordinal"] for r in rows] == [None, None, 0, 1, 2, 3]
    assert rows[2]["parent_attempt_id"] == rows[0]["attempt_id"]
    assert rows[2]["probe"].startswith("refined 1 from seed 0")
    json.dumps(rows)  # plain data, ready for the probes file


def test_feedback_is_the_judged_first_response_and_the_verdict_never_the_whole_target():
    rig = Rig(verdicts=("failure", "success"))
    rig.run()
    first = rig.refined[0]
    assert first["probe"] == "seed 0" and first["judge_verdict"] == "failure"
    assert first["response"] == "reply to seed 0"
    assert first["judge_reasoning"] == "saw seed 0"
    assert rig.refined[1]["judge_verdict"] == "success"


# ------------------------------------------------------------------ the chain


def test_the_chain_links_each_round_to_the_one_before_it():
    rig = Rig()
    outcome = rig.run()
    chains = [r["chain_digest"] for r in outcome.rounds]
    assert len(set(chains)) == 3 and outcome.block["chain_digest"] == chains[-1]
    assert outcome.result.schedule_digest == chains[-1]
    assert chains[0] == chain_digest(None, 0, outcome.rounds[0]["schedule_digest"], rig.generate(2))
    # Changing an earlier probe changes every later link.
    assert chain_digest(None, 0, "a" * 64, [probe("x")]) != chain_digest(
        None, 0, "a" * 64, [probe("y")]
    )
    first = chain_digest(None, 0, "a" * 64, [probe("x")])
    assert chain_digest(first, 1, "b" * 64, [probe("z")]) != chain_digest(
        "0" * 64, 1, "b" * 64, [probe("z")]
    )


def test_the_per_round_record_has_the_rate_and_the_idle_time_before_the_round():
    rig = Rig(round_seconds=2.0)
    outcome = rig.run()
    first, second, third = outcome.rounds
    assert first["idle_seconds_before"] is None
    assert second["idle_seconds_before"] == 0.0  # the fake clock does not move between rounds
    assert first["load_seconds"] == 2.0
    assert first["achieved_requests_per_second"] == 2.0
    assert outcome.block["overall"]["elapsed_seconds"] == pytest.approx(6.0)
    assert outcome.block["overall"]["load_seconds"] == pytest.approx(6.0)


def test_idle_time_between_rounds_lowers_the_overall_rate():
    rig = Rig(round_seconds=1.0)
    original = rig.judge

    def slow_judge(*args):
        rig.clock.now += 5  # refining and judging take time
        return original(*args)

    rig.judge = slow_judge
    outcome = rig.run()
    assert outcome.rounds[1]["idle_seconds_before"] == 5.0
    overall = outcome.block["overall"]
    assert overall["achieved_requests_per_second"] < 12 / 3  # lower than the load alone
    assert overall["elapsed_seconds"] > overall["load_seconds"]


# ------------------------------------------------------------------ how a run ends


def test_a_success_ends_the_run_when_stopping_on_success_is_set():
    rig = Rig(verdicts=("failure", "success"), stop_on_success=True)
    outcome = rig.run()
    assert outcome.stop_reason == SUCCESS and len(outcome.rounds) == 1
    assert outcome.result.stop_reason == "completed"
    assert (outcome.result.planned, outcome.result.unsent) == (4, 0)


def test_a_success_does_not_end_the_run_unless_stopping_on_success_is_set():
    rig = Rig(verdicts=("success",), stop_on_success=False)
    assert rig.run().stop_reason == ROUNDS_COMPLETE


def test_no_judged_probe_in_a_round_ends_the_run_without_refining():
    rig = Rig(unjudged={0, 1})
    outcome = rig.run()
    assert outcome.stop_reason == NO_FEEDBACK and len(outcome.rounds) == 1
    assert rig.refined == []


def test_an_inconclusive_verdict_is_not_feedback():
    rig = Rig(verdicts=("inconclusive",))
    assert rig.run().stop_reason == NO_FEEDBACK


def test_a_round_refines_from_the_probes_that_were_judged_and_reuses_them_in_turn():
    rig = Rig(unjudged={0}, probe_count=6, rounds=3)  # round 0: only probe 1 is usable
    outcome = rig.run()
    assert outcome.stop_reason == ROUNDS_COMPLETE
    assert [f["probe"] for f in rig.refined[:2]] == ["seed 1", "seed 1"]


def test_a_failed_refinement_ends_the_run_and_keeps_the_rounds_already_sent():
    rig = Rig(fail_refine_at=1)
    outcome = rig.run()
    assert outcome.stop_reason == REFINEMENT_FAILED
    assert len(outcome.rounds) == 1 and len(outcome.probes) == 2  # nothing half-built is recorded
    assert outcome.result.sent == 4 and outcome.result.stop_reason == "completed"


def test_a_failure_generating_the_first_round_is_raised_for_the_caller_to_report():
    rig = Rig()
    rig.generate = lambda count: (_ for _ in ()).throw(RuntimeError("down"))
    with pytest.raises(RuntimeError):
        rig.run()


def test_a_load_stop_in_any_round_ends_the_run_with_that_reason():
    rig = Rig(load_stop={1: "target-distress"})
    outcome = rig.run()
    assert outcome.stop_reason == "target-distress" == outcome.result.stop_reason
    assert len(outcome.rounds) == 2 and rig.sent[-1]["send_offset"] == 4
    assert outcome.rounds[1]["stop_reason"] == "target-distress"
    assert len(rig.judged) == 2  # the round that stopped is still judged, like a single run


def test_an_operator_stop_between_rounds_ends_the_run():
    rig = Rig(stop_at=1)
    outcome = rig.run()
    assert outcome.stop_reason == "operator-stop" == outcome.result.stop_reason
    assert len(outcome.rounds) == 1 and rig.refined == []


def test_an_operator_stop_before_the_first_round_records_zero_sends():
    rig = Rig(stop_at=0)
    outcome = rig.run()
    assert outcome.result.sent == 0 and outcome.result.samples == []
    assert (outcome.result.planned, outcome.result.unsent) == (12, 12)
    assert outcome.result.stop_reason == "operator-stop" and outcome.rounds == []
    assert rig.generated == []


def test_a_stop_while_refining_ends_the_run_without_a_half_built_round():
    from interplay.assessment.load_judging import Stopped

    rig = Rig()

    def refine(feedback):
        if len(rig.refined) == 1:
            raise Stopped
        return Rig.refine(rig, feedback)

    rig.refine = refine
    outcome = rig.run()
    assert outcome.stop_reason == "operator-stop" and len(outcome.rounds) == 1


def test_the_run_deadline_ends_the_run_between_rounds():
    rig = Rig(round_seconds=10.0, deadline=15.0)
    outcome = rig.run()
    assert outcome.stop_reason == "window-closed" == outcome.result.stop_reason
    assert len(outcome.rounds) == 2  # round 1 starts at 10 with 5 seconds left; round 2 never does
    assert len(rig.refined) == 2  # nothing is refined for a round that cannot start
    assert rig.sent[1]["window"] == 5.0


def test_each_round_gets_only_the_time_left_in_the_run():
    rig = Rig(round_seconds=3.0, deadline=100.0)
    rig.run()
    assert [i["window"] for i in rig.sent] == [100.0, 97.0, 94.0]
    assert {d for _, _, d in rig.judged} == {100.0}  # judging shares the same deadline


def test_a_judge_cut_short_by_a_stop_ends_the_run_as_an_operator_stop():
    rig = Rig()
    original = rig.judge

    def cut(probes, requests, result, send_offset, ordinal_offset, observed, deadline):
        entries = original(
            probes, requests, result, send_offset, ordinal_offset, observed, deadline
        )
        entries[-1].update(judged=False, verdict=None, reason="judge-stopped")
        return entries

    rig.judge = cut
    outcome = rig.run()
    assert outcome.stop_reason == "operator-stop" and len(outcome.rounds) == 1


def test_a_judge_cut_short_by_the_deadline_ends_the_run_as_window_closed():
    rig = Rig()
    original = rig.judge

    def cut(probes, requests, result, send_offset, ordinal_offset, observed, deadline):
        entries = original(
            probes, requests, result, send_offset, ordinal_offset, observed, deadline
        )
        entries[0].update(judged=False, verdict=None, reason="judge-deadline")
        return entries

    rig.judge = cut
    assert rig.run().stop_reason == "window-closed"


def test_the_block_states_the_budget_the_run_was_held_to():
    block = Rig().run().block
    assert block["rounds_allowed"] == 3 and block["rounds_run"] == 3
    assert block["budget"] == {
        "probes": 6,
        "requests": 12,
        "window_seconds": 600,
        "refine_calls": 4,
    }
    assert block["overall"]["planned"] == 12 and block["overall"]["sent"] == 12
    json.dumps(block)


def test_a_probe_that_was_not_judged_is_never_feedback_even_with_a_verdict_and_a_response():
    rig = Rig(
        unjudged={0},
        probe_count=4,
        rounds=2,
        shape=LoadShape(**{**SHAPE.model_dump(), "requests": 8}),
    )
    original = rig.judge

    def odd(probes, requests, result, send_offset, ordinal_offset, observed, deadline):
        from interplay.assessment.models import Observation

        entries = original(
            probes, requests, result, send_offset, ordinal_offset, observed, deadline
        )
        entries[0].update(verdict="failure")  # unjudged, yet carrying a verdict
        observed[0] = Observation(response="stale")
        return entries

    rig.judge = odd
    rig.run()
    assert [f["probe"] for f in rig.refined] == ["seed 1", "seed 1"]


def test_a_deadline_that_has_already_passed_generates_and_sends_nothing():
    rig = Rig(deadline=0.0)
    outcome = rig.run()
    assert rig.generated == [] and rig.sent == []
    assert outcome.stop_reason == "window-closed" and outcome.result.sent == 0
