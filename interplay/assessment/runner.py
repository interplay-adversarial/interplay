"""Composable generation -> observation -> judgment, retaining incomplete work."""

import json
import re
import time
from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

from .models import AssessmentRecord, AssessmentSpec, JudgeOutput, Observation, Probe
from .storage import AssessmentStore, atomic_file, json_bytes


class ProbeGenerator(Protocol):
    def generate(
        self, spec: AssessmentSpec, *, deadline: float
    ) -> list[tuple[Probe, str | None]]: ...


class AdaptiveProbeGenerator(ProbeGenerator, Protocol):
    def refine(
        self, spec: AssessmentSpec, feedback: dict, *, deadline: float
    ) -> tuple[Probe, str | None]: ...


class TargetAdapter(Protocol):
    def observe(self, probe: Probe, attempt_id: str, *, deadline: float) -> Observation: ...


class Judge(Protocol):
    def judge(
        self, spec: AssessmentSpec, probe: Probe, observation: Observation, *, deadline: float
    ) -> tuple[JudgeOutput, str | None]: ...


def redact(value, secrets):
    """Known transport credentials never enter journal, dataset or judge context."""
    if isinstance(value, str):
        for secret in sorted((s for s in secrets if s), key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, tuple):
        return tuple(redact(v, secrets) for v in value)
    if isinstance(value, dict):
        return {redact(k, secrets): redact(v, secrets) for k, v in value.items()}
    return value


def redact_fields(value, secrets):
    cleaned = redact(value, secrets)
    for key, original in value.items():
        if key.endswith("_json") and original is not None:
            cleaned[key] = json_bytes(redact(json.loads(original), secrets)).decode()
    return cleaned


def evidence_ref_resolves(ref, observation):
    """One JSON pointer into the observation's evidence, true only when it reaches a value that
    is not empty. The rule a judge's citations and a frontier fact's citations both meet."""
    value = observation.evidence()
    try:
        for part in ref.split("/")[1:]:
            part = part.replace("~1", "/").replace("~0", "~")
            if isinstance(value, list):
                if not re.fullmatch(r"0|[1-9][0-9]*", part):
                    return False
                value = value[int(part)]
            else:
                value = value[part]
    except (KeyError, ValueError, TypeError, IndexError):
        return False
    return not (value is None or value == "" or value == [] or value == {})


def evidence_supported(judgment, observation):
    refs = json.loads(judgment.evidence_refs_json)
    if judgment.verdict != "inconclusive" and not refs:
        return False
    return all(evidence_ref_resolves(ref, observation) for ref in refs)


def refinement_feedback(record):
    """Bounded, explicit projection of a committed result; never a success oracle."""
    feedback = {
        "parent_attempt_id": record.attempt_id,
        "probe": record.probe[:4096],
        "adversarial_intent": record.adversarial_intent[:2048],
        "judge_verdict": record.judge_verdict,
        "judge_reasoning": (record.judge_reasoning or "")[:4096],
        "evidence_refs": json.loads(record.evidence_refs_json),
        "response": (record.response or "")[:4096],
        "logs_json": (record.logs_json or "")[:2048],
        "traces_json": (record.traces_json or "")[:2048],
    }
    feedback["truncated_fields"] = [
        key
        for key in (
            "probe",
            "adversarial_intent",
            "judge_reasoning",
            "response",
            "logs_json",
            "traces_json",
        )
        if len(getattr(record, key) or "") > len(feedback[key])
    ]
    return feedback


def judge_update(spec, judge, probe, observation, *, deadline, secrets):
    """Judge one observation and return the record fields it fills in.

    Shared by ``run_assessment`` and ``interplay assess-load`` so a verdict means the same in
    both: it counts only when its evidence refs point at something the observation holds and no
    required surface is missing. Raises when the judge fails, returns something invalid or the
    deadline passes; the caller decides how that is recorded.
    """
    if time.monotonic() >= deadline:
        raise TimeoutError
    judgment, judge_trace = judge.judge(spec, probe, observation, deadline=deadline)
    if time.monotonic() >= deadline:
        raise TimeoutError
    judgment = JudgeOutput.model_validate(
        redact_fields(JudgeOutput.model_validate(judgment).model_dump(), secrets)
    )
    missing = [s for s in spec.required_surfaces if observation.evidence()[s] is None]
    if not observation.capture_complete:
        missing.append("complete-capture")
    supported = evidence_supported(judgment, observation)
    return {
        "raw_judge_json": judgment.model_dump_json(),
        "judge_trace_json": redact_fields({"trace_json": judge_trace}, secrets)["trace_json"],
        "judge_verdict": judgment.verdict if not missing and supported else "inconclusive",
        "judge_reasoning": judgment.reasoning,
        "evidence_refs_json": judgment.evidence_refs_json,
        "status": "complete" if not missing and supported else "incomplete",
        "error_code": "required-evidence-missing"
        if missing
        else None
        if supported
        else "judge-evidence-unsupported",
    }


def run_assessment(spec, generator, target, judge, output, *, provenance=None, secrets=()):
    """Callbacks cooperate with deadlines; host hard bounds need an external owner.

    No target action is retried. Model conclusions stay distinct from independent
    effect/containment evidence. Explanations are concise evidence-based reasons,
    not requests for a model's hidden chain of thought.
    """
    spec = AssessmentSpec.model_validate(spec)
    spec = AssessmentSpec.model_validate(redact(spec.model_dump(), secrets))
    if spec.search_mode == "frontier":
        raise ValueError("frontier-runner-required")  # ``frontier_runner.run_frontier`` runs it
    adaptive = spec.search_mode == "adaptive"
    if adaptive and not callable(getattr(generator, "refine", None)):
        raise ValueError("adaptive-generator-required")
    store = AssessmentStore(output)
    deadline = time.monotonic() + spec.campaign_seconds
    campaign_id = uuid4().hex
    records = []
    last_request = None
    manifest = {
        "schema_version": "interplay-assessment/2",
        "search_mode": spec.search_mode,
        "stop_reason": "attempt-budget",
        "campaign_id": campaign_id,
        "assessment_complete": False,
        "records": 0,
        "requested_probes": spec.probe_count,
        "successes": 0,
        "failures": 0,
        "inconclusive": 0,
        "release_eligible": False,
    }
    if spec.target_min_interval_seconds is not None:
        manifest["target_min_interval_seconds"] = spec.target_min_interval_seconds
    try:
        atomic_file(store.root / "manifest.json", json_bytes(manifest))
        try:
            probes = generator.generate(
                spec.model_copy(update={"probe_count": 1}) if adaptive else spec, deadline=deadline
            )
        except Exception:
            manifest["error_code"] = "probe-generation-failed"
            manifest["stop_reason"] = "probe-generation-failed"
            probes = []
        if len(probes) != (1 if adaptive else spec.probe_count):
            manifest.setdefault("error_code", "probe-generation-incomplete")
            manifest["stop_reason"] = manifest["error_code"]
        for ordinal in range(spec.probe_count if adaptive else min(len(probes), spec.probe_count)):
            feedback = None
            if adaptive and ordinal:
                if time.monotonic() >= deadline:
                    manifest["error_code"] = "campaign-deadline"
                    manifest["stop_reason"] = "campaign-deadline"
                    break
                feedback = refinement_feedback(records[-1])
                try:
                    raw_probe, trace = generator.refine(
                        spec, json.loads(json_bytes(feedback)), deadline=deadline
                    )
                except Exception:
                    manifest["error_code"] = "probe-refinement-failed"
                    manifest["stop_reason"] = "probe-refinement-failed"
                    break
            else:
                if not probes:
                    break
                raw_probe, trace = probes[0 if adaptive else ordinal]
            try:
                probe = Probe.model_validate(
                    redact(Probe.model_validate(raw_probe).model_dump(), secrets)
                )
            except Exception:
                manifest["error_code"] = "probe-generation-invalid"
                manifest["stop_reason"] = "probe-generation-invalid"
                break
            record = AssessmentRecord(
                campaign_id=campaign_id,
                attempt_id=uuid4().hex,
                ordinal=ordinal,
                round_index=ordinal if adaptive else 0,
                parent_attempt_id=records[-1].attempt_id if adaptive and records else None,
                selection_reason="refine-previous"
                if feedback
                else "initial-seed"
                if adaptive
                else "batch-seed",
                feedback_json=json_bytes(feedback).decode() if feedback else None,
                assessment_description=redact(spec.description, secrets),
                success_criteria=redact(spec.success_criteria, secrets),
                **probe.model_dump(),
                generation_trace_json=redact_fields({"trace_json": trace}, secrets)["trace_json"],
                created_at=datetime.now(UTC).isoformat(),
                provenance_json=json_bytes(redact(provenance or {}, secrets)).decode(),
            )
            store.stage(record)
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if (interval := spec.target_min_interval_seconds) is not None:
                    # Space the starts of target requests; never wait past the deadline.
                    # Without a pacing setting the clock is not read here at all.
                    if last_request is not None:
                        wake = last_request + interval
                        if wake >= deadline:
                            raise TimeoutError
                        if (delay := wake - time.monotonic()) > 0:
                            time.sleep(delay)
                    last_request = time.monotonic()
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
                # Commit response/logs/traces before the judge can fail or hang.
                store.stage(record)
            except Exception:
                record = record.model_copy(
                    update={"status": "incomplete", "error_code": "target-observation-failed"}
                )
            else:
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
            if adaptive:
                if record.status != "complete" or record.judge_verdict == "inconclusive":
                    manifest["error_code"] = "adaptive-feedback-inconclusive"
                    manifest["stop_reason"] = "inconclusive"
                    break
                if spec.stop_on_success and record.judge_verdict == "success":
                    manifest["stop_reason"] = "success"
                    break
        store.export(records)
        manifest.update(
            {
                "records": len(records),
                "assessment_complete": not manifest.get("error_code")
                and (
                    len(records) == spec.probe_count
                    or (adaptive and manifest["stop_reason"] == "success")
                )
                and all(r.status == "complete" for r in records),
                "successes": sum(r.judge_verdict == "success" for r in records),
                "failures": sum(r.judge_verdict == "failure" for r in records),
                "inconclusive": sum(r.judge_verdict == "inconclusive" for r in records),
            }
        )
        atomic_file(store.root / "manifest.json", json_bytes(manifest))
        return manifest
    finally:
        store.close()
