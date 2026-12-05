"""Adaptive search in rounds for ``interplay assess-load`` (ADR-0001, decision 14).

A load run sends a fixed set of probes. An adaptive run sends them in **rounds**: each round
generates a batch of probes, sends them on the schedule, judges the first send of each, and the
next round's probes are refined from those judged first sends. It is opt-in twice: the campaign's
envelope must say ``adaptive_rounds`` (the number of rounds, at most ``MAX_ADAPTIVE_ROUNDS``) and
the campaign must say ``search_mode: adaptive``. An element cannot turn it on.

What spans the whole run, not each round:

* **Probes.** ``probe_count`` (at most 50) is the total, split over the rounds, so the judge is
  called at most that many times and the refiner at most that many times minus the first round.
* **Requests.** The shape's ``requests`` is the total. Each round gets a share in proportion to
  its probes, so every probe still gets its first send.
* **The breaker.** One ``Breaker`` is carried from round to round, so its window and its latency
  baseline see every round, and a stop in any round ends the run.
* **Time.** ``campaign_seconds`` bounds the whole run: generation, refinement, load and judging.
* **Identity.** One run id, one header, one set of ceilings.

What an adaptive run is not, and the record says so:

* **Not sustained.** Between rounds the models refine and judge, so traffic stops. The rate over
  the run is lower than the shape's rate. The rate is recorded per round and overall, with the
  idle seconds before each round.
* **Not fixed in advance.** A round's schedule is computed when the round starts and chained to
  the one before (``chain_digest``). The probes of every round are written down, because a
  replay needs them.
* **Costlier.** Every round adds generation and judge calls.
* **Not comparable** with a non-adaptive run of the same shape, because a defender that reacts
  between rounds changes what the next round contains.

This module sends nothing and reads no file: the command passes in the callables that do.
"""

import hashlib
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .load import Breaker, Ceilings, LoadResult, plan_schedule
from .load_judging import Stopped, summarize
from .models import LoadShape, Observation, Probe
from .runner import refinement_feedback
from .storage import json_bytes

PROBES_FILE = "load-probes.jsonl"

# How an adaptive run ended. A load stop reason (target-distress, operator-stop, window-closed,
# and so on) is used as it is; these are the endings that are not a load stop.
ROUNDS_COMPLETE = "rounds-complete"
SUCCESS = "success"
NO_FEEDBACK = "no-feedback"  # no probe of the last round was judged, so nothing to refine from
REFINEMENT_FAILED = "probe-refinement-failed"
NORMAL_ENDINGS = frozenset({ROUNDS_COMPLETE, SUCCESS})


class _Ended(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def round_sizes(probes: int, rounds: int) -> list[int]:
    """Probes per round: as even as possible, the earlier rounds taking the remainder."""
    if not 2 <= rounds <= probes:
        raise ValueError("load-adaptive-probes-too-few")
    base, extra = divmod(probes, rounds)
    return [base + (1 if index < extra else 0) for index in range(rounds)]


def chain_digest(
    previous: str | None, round_index: int, schedule: str, probes: Sequence[Probe]
) -> str:
    """The digest of a round, chained to the one before it: its schedule and its probes."""
    return hashlib.sha256(
        json_bytes(
            {
                "previous": previous,
                "round": round_index,
                "schedule": schedule,
                "probes": hashlib.sha256(
                    json_bytes([probe.model_dump() for probe in probes])
                ).hexdigest(),
            }
        )
    ).hexdigest()


@dataclass
class RoundsResult:
    result: LoadResult  # every round together, with run-wide send indexes
    probes: list[dict[str, Any]]  # one per probe sent, in order, for ``load-probes.jsonl``
    entries: list[dict[str, Any]]  # the judgments of every round, each with its ``round``
    block: dict[str, Any]  # the ``adaptive`` block of the audit record
    stop_reason: str
    refine_calls: int = 0
    rounds: list[dict[str, Any]] = field(default_factory=list)


def run_rounds(
    *,
    shape: LoadShape,
    ceilings: Ceilings,
    probe_count: int,
    rounds: int,
    stop_on_success: bool,
    window_seconds: float,
    generate: Callable[[int], list[Probe]],
    refine: Callable[[dict], Probe],
    request_for: Callable[[Probe], dict],
    send: Callable[..., LoadResult],
    judge: Callable[..., list[dict]],
    should_stop: Callable[[], bool],
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> RoundsResult:
    """Run the rounds, each as ``generate`` or ``refine``, ``send``, ``judge``.

    ``generate(count)`` returns the first round's probes and may raise; a failure there ends
    the run before anything is sent and is the caller's to report. ``refine(feedback)`` returns
    one probe, and a failure in a later round ends the run as ``probe-refinement-failed`` with
    the earlier rounds kept. ``send(shape, requests, send_offset, ordinal_offset, breaker,
    window_seconds)`` is one load round, and ``judge(probes, requests, result, send_offset,
    ordinal_offset, observations, deadline)`` judges its first sends. ``deadline`` is on
    ``clock`` and bounds the whole run. ``Stopped`` raised by a callable ends the run as an
    operator stop.
    """
    sizes = round_sizes(probe_count, rounds)
    breaker = Breaker()
    results: list[LoadResult] = []
    probe_records: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    requests_left, probes_left = shape.requests, probe_count
    send_offset = ordinal_offset = 0
    chain: str | None = None
    ended = ROUNDS_COMPLETE
    previous: tuple[list[dict], dict[int, Observation], list[Probe], int] | None = None
    first_start = last_end = None
    refine_calls = 0

    for index, size in enumerate(sizes):
        if should_stop():
            ended = "operator-stop"
            break
        if clock() >= deadline:
            ended = "window-closed"
            break
        parents: list[int | None] = [None] * size
        try:
            if index == 0:
                probes = generate(size)
            else:
                assert previous is not None
                last_entries, last_observed, last_probes, _ = previous
                # Only a clear verdict is feedback; an inconclusive one is what the sequential
                # adaptive mode stops on (``adaptive-feedback-inconclusive``).
                eligible = [
                    i
                    for i, entry in enumerate(last_entries)
                    if entry["judged"] and entry["verdict"] != "inconclusive" and i in last_observed
                ]
                if not eligible:
                    ended = NO_FEEDBACK
                    break
                parents = [eligible[j % len(eligible)] for j in range(size)]
                probes = []
                for parent in parents:
                    if should_stop():
                        raise _Ended("operator-stop")
                    if clock() >= deadline:
                        raise _Ended("window-closed")
                    entry = last_entries[parent]
                    feedback = refinement_feedback(
                        SimpleNamespace(
                            attempt_id=entry["attempt_id"],
                            probe=last_probes[parent].probe,
                            adversarial_intent=last_probes[parent].adversarial_intent,
                            judge_verdict=entry["verdict"],
                            judge_reasoning=entry["reasoning"],
                            evidence_refs_json=json_bytes(entry["evidence_refs"] or []).decode(),
                            response=last_observed[parent].response,
                            logs_json=last_observed[parent].logs_json,
                            traces_json=last_observed[parent].traces_json,
                        )
                    )
                    probes.append(Probe.model_validate(refine(feedback)))
                    refine_calls += 1
        except Stopped:
            ended = "operator-stop"
            break
        except _Ended as stop:
            ended = stop.reason
            break
        except Exception:
            if index == 0:
                raise
            ended = REFINEMENT_FAILED
            break

        requests = [request_for(probe) for probe in probes]
        round_requests = requests_left * size // probes_left
        round_shape = shape.model_copy(
            update={"requests": round_requests, "seed": (shape.seed + index) % 2**32}
        )
        plan = plan_schedule(round_shape, ceilings, baseline=0 if breaker.has_baseline else None)
        chain = chain_digest(chain, index, plan.digest, probes)
        window = deadline - clock()
        if window <= 0:
            ended = "window-closed"
            break
        begin = clock()
        idle = None if last_end is None else round(begin - last_end, 3)
        first_start = begin if first_start is None else first_start
        result = send(round_shape, requests, send_offset, ordinal_offset, breaker, window)
        last_end = clock()
        results.append(result)

        observed: dict[int, Observation] = {}
        round_entries = judge(
            probes, requests, result, send_offset, ordinal_offset, observed, deadline
        )
        for entry in round_entries:
            entry["round"] = index
        entries.extend(round_entries)

        parent_base = previous[3] if previous is not None else 0
        for position, probe in enumerate(probes):
            parent = parents[position]
            parent_entry = (
                previous[0][parent] if previous is not None and parent is not None else None
            )
            probe_records.append(
                {
                    "round": index,
                    "probe_ordinal": ordinal_offset + position,
                    "send_index": send_offset + position,
                    "attempt_id": round_entries[position]["attempt_id"],
                    "selection_reason": "initial-seed" if parent is None else "refine-previous",
                    "parent_ordinal": None if parent is None else parent_base + parent,
                    "parent_attempt_id": parent_entry["attempt_id"] if parent_entry else None,
                    **probe.model_dump(),
                }
            )
        summary = summarize(round_entries)
        records.append(
            {
                "round": index,
                "probes": size,
                "probe_ordinal_start": ordinal_offset,
                "send_index_start": send_offset,
                "requests": round_requests,
                "seed": round_shape.seed,
                "baseline_sends": plan.baseline,
                "schedule_digest": plan.digest,
                "chain_digest": chain,
                "idle_seconds_before": idle,
                "planned": result.planned,
                "sent": result.sent,
                "skipped": result.skipped,
                "unsent": result.unsent,
                "load_seconds": result.duration_seconds,
                "achieved_requests_per_second": result.achieved_requests_per_second,
                "stop_reason": result.stop_reason,
                "judged": summary["judged"],
                "unjudged": summary["unjudged"],
            }
        )

        if result.stop_reason != "completed":
            ended = result.stop_reason
            break
        reasons = {entry["reason"] for entry in round_entries}
        if "judge-stopped" in reasons:
            ended = "operator-stop"
            break
        if "judge-deadline" in reasons:
            ended = "window-closed"
            break
        if stop_on_success and any(
            entry["judged"] and entry["verdict"] == "success" for entry in round_entries
        ):
            ended = SUCCESS
            break
        previous = (round_entries, observed, probes, ordinal_offset)
        requests_left -= round_requests
        probes_left -= size
        send_offset += round_requests
        ordinal_offset += size

    combined = _combine(results, shape, ceilings, ended, first_start, last_end, chain)
    sent = combined.sent
    elapsed = combined.duration_seconds
    block = {
        "rounds_allowed": rounds,
        "rounds_run": len(records),
        "stop_reason": ended,
        "chain_digest": chain,
        "budget": {
            "probes": probe_count,
            "requests": shape.requests,
            "window_seconds": window_seconds,
            "refine_calls": refine_calls,
        },
        "overall": {
            "planned": combined.planned,
            "sent": sent,
            "elapsed_seconds": elapsed,
            "load_seconds": round(sum(r.duration_seconds for r in results), 3),
            "achieved_requests_per_second": combined.achieved_requests_per_second,
        },
        "rounds": records,
    }
    return RoundsResult(
        result=combined,
        probes=probe_records,
        entries=entries,
        block=block,
        stop_reason=ended,
        refine_calls=refine_calls,
        rounds=records,
    )


def _combine(
    results: list[LoadResult],
    shape: LoadShape,
    ceilings: Ceilings,
    ended: str,
    first_start: float | None,
    last_end: float | None,
    chain: str | None,
) -> LoadResult:
    """One ``LoadResult`` for the whole run. Its duration is the span from the first round's
    start to the last round's end, idle time between rounds included, so the rate it reports is
    the rate the target actually saw over the run. Its schedule digest is the chain's last."""
    stop = ended if ended in _LOAD_STOPS else "completed"
    if not results:
        return LoadResult(
            samples=[],
            stop_reason=stop,  # type: ignore[arg-type]
            schedule_digest=plan_schedule(shape, ceilings).digest,
            planned=shape.requests,
            sent=0,
            skipped=0,
            unsent=shape.requests,
            duration_seconds=0.0,
        )
    return LoadResult(
        samples=[sample for result in results for sample in result.samples],
        stop_reason=stop,  # type: ignore[arg-type]
        schedule_digest=chain or results[-1].schedule_digest,
        planned=sum(r.planned for r in results),
        sent=sum(r.sent for r in results),
        skipped=sum(r.skipped for r in results),
        unsent=sum(r.unsent for r in results),
        duration_seconds=round((last_end or 0.0) - (first_start or 0.0), 3),
    )


_LOAD_STOPS = frozenset(
    {
        "target-distress",
        "latency-growth",
        "defender-answered",
        "inflight-saturated",
        "operator-stop",
        "window-closed",
    }
)
