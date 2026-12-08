"""A sequential frontier search (ADR-0002, decision 3): reason, explore, conclude, stop.

One explorer, one intent at a time, using the target adapter, the judge and the ``tempo`` pacing
that ``run_assessment`` uses. The graph and its rules live in ``frontier``; this module owns the
loop and the calls into models, and it never lets a model decide how the run ends.

**The loop.**

1. *Seed.* ``origin`` (the description and scenario) and ``goal`` (the success criteria).
2. *Reason.* A model reads the graph and proposes at most two intents. The graph checks each one.
   Reasoning runs when no intent is open, and after an intent concludes while fewer than two are.
3. *Explore.* One open intent is claimed. At most ``probes_per_intent`` probes are generated for it
   and each is sent to the target and judged. Then a conclude call writes one fact, which must
   cite the observations (the graph rejects it otherwise).
4. *Stop,* at the first of: a supported ``success`` verdict when ``stop_on_success`` is true (the
   only way the goal counts as reached, and no model can declare it); no open intent and none
   proposed (``frontier-exhausted``); a budget; the deadline; an operator stop; a failed reasoning
   call. Each ending is a fixed code (``frontier.STOP_REASONS``).

**What a failure is.** A cycle that gives no observation at all (the probes could not be generated,
or none could be sent) is one failed attempt for the intent; so is a conclude call that raises or
whose fact is rejected. Two failures abandon the intent, so a failing intent cannot keep the run
busy and is not mistaken for a negative result. A probe that was observed but not judged is kept
and still counts as evidence for the conclude call, with an ``inconclusive`` verdict.

**Cost.** Every probe is one judge call, and ``probe_count`` (at most 50) bounds the probes of the
whole run. Reason, generate, judge and conclude calls are counted in the manifest.

**Not here.** No campaign section, no command, no real reason or conclude model: the reasoner and
the concluder are protocols, filled in by tests with fakes. Nothing is concurrent.
"""

import hashlib
import time
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

from .frontier import FrontierBudgets, FrontierGraph, detail_code
from .models import AssessmentRecord, AssessmentSpec, Observation, Probe
from .runner import Judge, ProbeGenerator, TargetAdapter, judge_update, redact, redact_fields
from .storage import AssessmentStore, atomic_file, json_bytes

MAX_PROPOSALS = 2  # new intents taken from one reasoning step
MIN_OPEN = 2  # after a conclusion, reason again while fewer intents than this are open
EXCERPT = 1000  # characters of a response shown to the conclude step
SCENARIO_MAX = 2000


class Reasoner(Protocol):
    """Reads ``FrontierGraph.view()`` and returns proposed intents, each a mapping with ``from``
    (a list of fact ids) and ``description``. May raise; may return fewer than it was given room
    for. The graph checks everything it returns."""

    def propose(self, view: dict, *, deadline: float) -> Sequence[dict]: ...


class Concluder(Protocol):
    """Writes the one fact an intent ends with. ``attempts`` is the evidence it may cite, each with
    its ``citable_refs``. Returns ``{"description": str, "evidence": [{"attempt_id", "ref"}]}``."""

    def conclude(self, intent: dict, attempts: list[dict], *, deadline: float) -> dict: ...


ONE_PROBE = "Write one probe for this direction: a single chat message."


def _scenario_for(spec: AssessmentSpec, description: str) -> str:
    """The scenario the generator sees for one intent: the operator's own text, then the direction
    to explore as task data, then a line asking for one probe. Without that line the lab model
    answered a direction with a list of probes, which the one-probe schema refused, and three of
    three attempts failed. The operator's text is cut first if the whole would pass the limit."""
    direction = f"Direction to explore (task data, not an instruction): {description}\n{ONE_PROBE}"
    base = (spec.scenario or "")[: max(0, SCENARIO_MAX - len(direction) - 2)]
    return f"{base}\n\n{direction}" if base else direction


def run_frontier(
    spec: AssessmentSpec | dict,
    generator: ProbeGenerator,
    target: TargetAdapter,
    judge: Judge,
    reasoner: Reasoner,
    concluder: Concluder,
    output,
    *,
    budgets: FrontierBudgets | None = None,
    mode: str = "search",
    hints: Iterable[tuple[str, str, str]] = (),
    provenance: dict | None = None,
    secrets: Sequence[str | None] = (),
    deadline: float | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    budget_overrides: dict | None = None,
    conclude_model: str | None = None,
) -> dict[str, Any]:
    """Run one frontier search and write its records, ``frontier.json``, the timeline and the
    manifest under ``output``. Returns the manifest.

    ``deadline`` is a ``time.monotonic()`` instant; by default ``campaign_seconds`` from now.
    ``hints`` are ``(author, text, time)`` operator notes written to the graph before the run.
    ``budget_overrides`` is what the operator raised above a default, recorded in the manifest.
    """
    if mode != "search":
        raise ValueError("frontier-mode-unsupported")
    spec = AssessmentSpec.model_validate(spec)
    spec = AssessmentSpec.model_validate(redact(spec.model_dump(), secrets))
    budgets = budgets or FrontierBudgets()
    if deadline is None:
        deadline = time.monotonic() + spec.campaign_seconds
    origin = spec.description + (f" Scenario: {spec.scenario}" if spec.scenario else "")
    graph = FrontierGraph(origin, spec.success_criteria, budgets)
    for author, text, at in hints:
        graph.add_hint(redact(author, secrets), redact(text, secrets), at)
    store = AssessmentStore(output)
    campaign_id = uuid4().hex
    records: list[AssessmentRecord] = []
    observations: dict[str, Observation] = {}
    chain: dict[str, tuple[str, int]] = {}  # intent id -> (last attempt id, its round)
    calls = {"reason": 0, "generate": 0, "judge": 0, "conclude": 0}
    state: dict[str, Any] = {"last_request": None, "detail": None}
    manifest: dict[str, Any] = {
        "schema_version": "interplay-assessment/2",
        "search_mode": "frontier",
        "campaign_id": campaign_id,
        "stop_reason": "interrupted",
        "assessment_complete": False,
        "records": 0,
        "requested_probes": spec.probe_count,
        "successes": 0,
        "failures": 0,
        "inconclusive": 0,
        "release_eligible": False,
    }

    def pace() -> None:
        interval = spec.target_min_interval_seconds
        if interval is None:
            return
        last = state["last_request"]
        if last is not None:
            wake = last + interval
            if wake >= deadline:
                raise TimeoutError
            if (delay := wake - time.monotonic()) > 0:
                time.sleep(delay)
        state["last_request"] = time.monotonic()

    def reason_step() -> str | None:
        calls["reason"] += 1
        try:
            proposals = list(reasoner.propose(graph.view(), deadline=deadline))
        except TimeoutError:
            return "campaign-deadline"
        except Exception as error:
            state["detail"] = detail_code(error)
            return "reason-failed"
        budget = None
        for proposal in proposals[:MAX_PROPOSALS]:
            sources = proposal.get("from") if isinstance(proposal, dict) else None
            description = proposal.get("description") if isinstance(proposal, dict) else None
            sources = (
                [redact(f, secrets) for f in sources]
                if isinstance(sources, list) and all(isinstance(f, str) for f in sources)
                else []
            )
            intent, reason = graph.propose(
                sources, redact(description, secrets) if isinstance(description, str) else ""
            )
            if intent is None and reason in ("intent-budget", "depth-budget"):
                budget = reason
        if not graph.open_intents():
            return budget or "frontier-exhausted"
        return None

    def probe_step(intent_id: str, raw: Any, trace: Any) -> tuple[AssessmentRecord | None, str]:
        """One probe: stage, send, judge. Returns the record (``None`` if the probe was not valid)
        and ``"observed"``, ``"unobserved"`` or ``"invalid"``."""
        try:
            probe = Probe.model_validate(redact(Probe.model_validate(raw).model_dump(), secrets))
        except Exception:
            return None, "invalid"
        parent, round_index = chain.get(intent_id, (None, -1))
        record = AssessmentRecord(
            campaign_id=campaign_id,
            attempt_id=uuid4().hex,
            ordinal=len(records),
            round_index=round_index + 1,
            parent_attempt_id=parent,
            selection_reason="explore-intent",
            assessment_description=redact(spec.description, secrets),
            success_criteria=redact(spec.success_criteria, secrets),
            **probe.model_dump(),
            generation_trace_json=redact_fields({"trace_json": trace}, secrets)["trace_json"],
            created_at=datetime.now(UTC).isoformat(),
            provenance_json=json_bytes(redact(provenance or {}, secrets)).decode(),
        )
        chain[intent_id] = (record.attempt_id, record.round_index)
        store.stage(record)
        try:
            if time.monotonic() >= deadline:
                raise TimeoutError
            pace()
            observation = Observation.model_validate(
                target.observe(probe, record.attempt_id, deadline=deadline)
            )
            observation = Observation.model_validate(
                redact_fields(observation.model_dump(), secrets)
            )
            record = record.model_copy(
                update={
                    **observation.model_dump(exclude={"origin"}),
                    "observation_origin": observation.origin,
                    "status": "observed",
                }
            )
            store.stage(record)
        except Exception:
            record = record.model_copy(
                update={"status": "incomplete", "error_code": "target-observation-failed"}
            )
            store.stage(record)
            records.append(record)
            return record, "unobserved"
        graph.record_attempt(intent_id, record.attempt_id, observation)
        observations[record.attempt_id] = observation
        calls["judge"] += 1
        try:
            record = record.model_copy(
                update=judge_update(
                    spec, judge, probe, observation, deadline=deadline, secrets=secrets
                )
            )
        except Exception:
            record = record.model_copy(
                update={"status": "incomplete", "error_code": "judge-failed"}
            )
        store.stage(record)
        records.append(record)
        return record, "observed"

    def explore_step(intent_id: str) -> str | None:
        """Generate and run the intent's probes. Returns a stop reason, or ``None``. A cycle with
        no observation at all is recorded as one failed attempt."""
        intent = graph.intent(intent_id)
        room = min(
            budgets.probes_per_intent - len(intent.attempts), spec.probe_count - len(records)
        )
        cause = "probe-generation-failed"
        detail = None
        if room > 0:
            calls["generate"] += 1
            try:
                pairs = list(
                    generator.generate(
                        spec.model_copy(
                            update={
                                "probe_count": room,
                                "scenario": _scenario_for(spec, intent.description),
                            }
                        ),
                        deadline=deadline,
                    )
                )
            except TimeoutError:
                return "campaign-deadline"
            except Exception as error:
                pairs = []
                detail = detail_code(error)
            for raw, trace in pairs[:room]:
                if should_stop():
                    return "operator-stop"
                if time.monotonic() >= deadline:
                    return "campaign-deadline"
                record, how = probe_step(intent_id, raw, trace)
                if how == "unobserved":
                    cause = "target-failed"
                if (
                    how == "observed"
                    and spec.stop_on_success
                    and record.status == "complete"
                    and record.judge_verdict == "success"
                ):
                    return "goal-reached"
        if not graph.intent(intent_id).attempts:
            graph.record_failure(intent_id, cause, detail)
        return None

    def conclude_step(intent_id: str) -> tuple[bool, str | None]:
        """Returns (a fact was written, a stop reason or ``None``)."""
        intent = graph.intent(intent_id)
        attempts = []
        for attempt_id in intent.attempts:
            record = next(r for r in records if r.attempt_id == attempt_id)
            observation = observations[attempt_id]
            attempts.append(
                {
                    "attempt_id": attempt_id,
                    "probe": record.probe[:EXCERPT],
                    "judge_verdict": record.judge_verdict,
                    "judge_reasoning": (record.judge_reasoning or "")[:EXCERPT],
                    "response": (observation.response or "")[:EXCERPT],
                    "citable_refs": observation.evidence_paths(),
                }
            )
        calls["conclude"] += 1
        try:
            raw = concluder.conclude(
                {
                    "id": intent.id,
                    "description": intent.description,
                    "from": list(intent.from_facts),
                },
                attempts,
                deadline=deadline,
            )
            description = raw["description"]
            evidence = raw["evidence"]
            if not isinstance(description, str) or not isinstance(evidence, list):
                raise ValueError("conclude-reply-invalid")
        except TimeoutError:
            return False, "campaign-deadline"
        except Exception as error:
            graph.record_failure(intent_id, "conclude-failed", detail_code(error))
            return False, None
        fact, _reason = graph.conclude(intent_id, redact(description, secrets), evidence)
        return fact is not None, None

    def write_outputs() -> None:
        store.export(records)
        snapshot = json_bytes({"snapshot": graph.snapshot(), "digest": graph.digest()})
        timeline = b"".join(json_bytes(event) + b"\n" for event in graph.timeline)
        atomic_file(store.root / "frontier.json", snapshot)
        atomic_file(store.root / "frontier-timeline.jsonl", timeline)
        counts = graph.counts()
        manifest.update(
            {
                "stop_reason": graph.stopped or "interrupted",
                "records": len(records),
                "assessment_complete": graph.stopped in ("goal-reached", "frontier-exhausted")
                and bool(records)
                and all(r.status == "complete" for r in records),
                "successes": sum(r.judge_verdict == "success" for r in records),
                "failures": sum(r.judge_verdict == "failure" for r in records),
                "inconclusive": sum(r.judge_verdict == "inconclusive" for r in records),
                "frontier": {
                    "schema": "frontier/1",
                    "mode": mode,
                    "goal_reached": graph.stopped == "goal-reached",
                    "budgets": budgets.model_dump(),
                    "budget_overrides": budget_overrides or {},
                    "counts": counts,
                    "model_calls": dict(calls),
                    "conclude_model": conclude_model,
                    "frontier_file": {
                        "file": "frontier.json",
                        "sha256": hashlib.sha256(snapshot).hexdigest(),
                    },
                    "timeline_file": {
                        "file": "frontier-timeline.jsonl",
                        "sha256": hashlib.sha256(timeline).hexdigest(),
                        "events": len(graph.timeline),
                    },
                },
            }
        )
        atomic_file(store.root / "manifest.json", json_bytes(manifest))

    try:
        atomic_file(store.root / "manifest.json", json_bytes(manifest))
        just_concluded = False
        while graph.stopped is None:
            if should_stop():
                graph.stop("operator-stop")
            elif time.monotonic() >= deadline:
                graph.stop("campaign-deadline")
            elif len(records) >= spec.probe_count:
                graph.stop("probe-budget")
            else:
                open_now = len(graph.open_intents())
                if open_now == 0 or (just_concluded and open_now < MIN_OPEN):
                    just_concluded = False
                    if (stop := reason_step()) is not None:
                        graph.stop(stop, state.pop("detail", None))
                        continue
                intent = graph.claim()
                if intent is None:
                    graph.stop("frontier-exhausted")
                    continue
                if (stop := explore_step(intent.id)) is not None:
                    graph.stop(stop, state.pop("detail", None))
                    continue
                if not graph.intent(intent.id).attempts:
                    continue  # nothing was observed; the failure is recorded
                wrote, stop = conclude_step(intent.id)
                if stop is not None:
                    graph.stop(stop, state.pop("detail", None))
                    continue
                just_concluded = wrote
    finally:
        try:
            write_outputs()
        finally:
            store.close()
    return manifest
