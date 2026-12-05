"""First-send judging for ``interplay assess-load``.

A load run sends each probe more than once. Only the **first planned send** of a probe is
judged: it is the one the engine keeps a body for (``LoadResult.first_bodies``), it goes out
before the schedule starts piling requests on, and a verdict then belongs to one named send.
Later sends of the same probe are load, not evidence, and nothing here reads their bodies.

A probe is **unjudged**, with a fixed reason, when its first send:

* was never planned or never went out because the run stopped first (``first-send-unsent``);
* was skipped by the in-flight cap (``first-send-skipped``). The next completed send is not
  judged in its place, so a verdict never moves to a send other than the one it names;
* did not return a usable chat response (``first-send-not-ok``, ``first-send-invalid``).

Judging also stops early, for the probes it has not reached, when the operator stops the run
(``judge-stopped``) or the judging deadline passes (``judge-deadline``). A judge that fails
(``judge-failed``), or whose verdict is not supported by the evidence (``judge-evidence-
unsupported``, ``required-evidence-missing``), leaves the probe unjudged with a verdict of
``inconclusive``, exactly as ``interplay assess`` records an incomplete attempt.

Judging happens after the load has stopped, against the judge endpoint, never the target, so it
cannot change the rate that was sent. The judge sees the first response body, so the body leaves
the machine for the judge endpoint; ``assess-load --judge`` records which endpoint that is.
"""

import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

from .endpoint import observation_from_response
from .load import LoadResult
from .models import Observation
from .runner import judge_update, redact_fields

JUDGMENTS_FILE = "load-judgments.jsonl"

UNJUDGED_REASONS = (
    "first-send-unsent",
    "first-send-skipped",
    "first-send-not-ok",
    "first-send-invalid",
    "judge-stopped",
    "judge-deadline",
    "judge-failed",
    "judge-evidence-unsupported",
    "required-evidence-missing",
)


class Stopped(BaseException):
    """Raised by the signal handler while a long call is running. It is not an ``Exception`` so a
    library's own ``except Exception`` cannot swallow the stop."""


def judge_first_sends(
    *,
    spec,
    probes: Sequence,
    requests: Sequence[dict],
    result: LoadResult,
    judge,
    secrets: Sequence[str | None],
    deadline: float,
    should_stop: Callable[[], bool],
    send_offset: int = 0,
    ordinal_offset: int = 0,
    observations: dict[int, Observation] | None = None,
) -> list[dict[str, Any]]:
    """One entry per probe, in order. ``judge`` has the ``Judge`` protocol of ``runner``.

    A round of an adaptive run passes the offsets of its first send and first probe, so the
    entries carry run-wide indexes while ``probes`` and ``requests`` stay the round's own.
    ``observations``, when given, is filled with the redacted observation of every probe that
    was sent to the judge, by round-local position. Nothing here writes it down: an adaptive
    run uses it as feedback for the next round and it never reaches a file.
    """
    by_index = {sample.send_index: sample for sample in result.samples}
    entries: list[dict[str, Any]] = []
    stopped = False
    for position, probe in enumerate(probes):
        ordinal = ordinal_offset + position
        index = send_offset + position
        sample = by_index.get(index)
        entry: dict[str, Any] = {
            "probe_ordinal": ordinal,
            "send_index": index,
            "attempt_id": sample.attempt_id if sample else None,
            "outcome": sample.outcome if sample else None,
            "judged": False,
            "verdict": None,
            "status": None,
            "reason": None,
            "reasoning": None,
            "evidence_refs": None,
        }
        entries.append(entry)
        if sample is None:
            entry["reason"] = "first-send-unsent"
            continue
        if sample.outcome == "skipped-inflight-cap":
            entry["reason"] = "first-send-skipped"
            continue
        if sample.outcome != "ok" or index not in result.first_bodies:
            entry["reason"] = "first-send-not-ok"
            continue
        if stopped or should_stop():
            stopped = True
            entry["reason"] = "judge-stopped"
            continue
        if time.monotonic() >= deadline:
            entry["reason"] = "judge-deadline"
            continue
        try:
            observation = Observation.model_validate(
                redact_fields(
                    observation_from_response(
                        json.loads(result.first_bodies[index]),
                        sample.attempt_id,
                        requests[position],
                    ).model_dump(),
                    secrets,
                )
            )
        except Exception:
            entry["reason"] = "first-send-invalid"
            continue
        if observations is not None:
            observations[position] = observation
        try:
            update = judge_update(
                spec, judge, probe, observation, deadline=deadline, secrets=secrets
            )
        except Stopped:
            stopped = True
            entry["reason"] = "judge-stopped"
            continue
        except Exception:
            entry["verdict"] = "inconclusive"
            entry["status"] = "incomplete"
            entry["reason"] = "judge-failed"
            continue
        entry["verdict"] = update["judge_verdict"]
        entry["status"] = update["status"]
        entry["reasoning"] = update["judge_reasoning"]
        entry["evidence_refs"] = json.loads(update["evidence_refs_json"])
        if update["status"] == "complete":
            entry["judged"] = True
        else:
            entry["reason"] = update["error_code"]
    return entries


def summarize(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Counts for the manifest and the command's summary line."""
    judged = [e for e in entries if e["judged"]]
    return {
        "probes": len(entries),
        "judged": len(judged),
        "unjudged": len(entries) - len(judged),
        "verdicts": dict(sorted(Counter(e["verdict"] for e in judged).items())),
        "unjudged_reasons": dict(
            sorted(Counter(e["reason"] for e in entries if not e["judged"]).items())
        ),
    }
