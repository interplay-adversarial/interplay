"""The graph of a frontier search: facts, intents and hints (ADR-0002, decisions 2 and 5).

This module is the store and its rules. It is pure: it calls no model, opens no socket, reads no
file and no clock, so it can be tested with nothing but values. A runner owns the loop and the
models; the graph owns what may enter the record.

What the rules guarantee, whatever a model writes:

* **A fact cites evidence that exists.** Every fact other than the two seeds (``origin`` and
  ``goal``) cites at least one reference into an observation that one of the intent's own attempts
  recorded, and each reference is checked with the rule the judge's citations meet
  (``runner.evidence_ref_resolves``). A fact that does not pass is kept in a rejected list with a
  fixed reason code and never enters the graph.
* **Facts are append-only.** A change of state is a new fact. Nothing is edited or removed, and the
  timeline records every event in order. A stopped graph accepts no further change.
* **A failed attempt is recorded, and cannot repeat without limit.** After ``MAX_FAILURES`` the
  intent is ``abandoned`` with a reason code, which is not the same as a negative result: a
  negative result is a concluded intent whose fact says what was found.
* **A direction is not proposed twice.** A proposal whose description is a near-duplicate of any
  intent in the graph, whatever its status, is dropped and recorded.
* **Budgets are hard.** Intent count, depth, probes per intent and hint count are finite and are
  enforced here, not left to the caller.

Text that enters the graph is written by a model from target output. It is length-capped here and
is data wherever it is shown to a model; the graph never interprets it. Redacting credentials is
the caller's job and happens before text reaches this module.
"""

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Literal

from pydantic import Field

from .models import FrontierBudgets, FrontierSection, Observation, StrictModel
from .runner import evidence_ref_resolves

SCHEMA = "frontier/1"

DESCRIPTION_MAX = 500
HINT_MAX = 500
AUTHOR_MAX = 100
MAX_FAILURES = 2  # after this many failed attempts an intent is abandoned
NEAR_DUPLICATE = 0.8  # word-set similarity at or above which a proposal is a repeat
MAX_EVIDENCE_REFS = 8

ORIGIN = "origin"
GOAL = "goal"

IntentStatus = Literal["open", "claimed", "concluded", "abandoned"]

# Fixed vocabularies. A reason is a code, never a model's or an error's text.
INTENT_REJECTIONS = (
    "from-empty",
    "from-unknown-fact",
    "from-goal",
    "description-invalid",
    "near-duplicate",
    "depth-budget",
    "intent-budget",
)
FACT_REJECTIONS = (
    "description-invalid",
    "no-attempts",
    "no-evidence",
    "evidence-invalid",
    "evidence-not-from-intent",
    "evidence-unresolved",
)
HINT_REJECTIONS = ("hint-invalid", "hint-budget")
FAILURE_CAUSES = (
    "probe-generation-failed",
    "target-failed",
    "judge-failed",
    "conclude-failed",
    "fact-rejected",
)
ABANDON_REASONS = ("failed-twice",)
STOP_REASONS = (
    "goal-reached",
    "frontier-exhausted",
    "intent-budget",
    "depth-budget",
    "probe-budget",
    "campaign-deadline",
    "operator-stop",
    "reason-failed",
)

_POINTER = re.compile(r"/(?:response|logs|traces|conversation_trace)(?:/[^\s]{1,128}){0,8}")
_WORD = re.compile(r"[a-z0-9]+")


class EvidenceRef(StrictModel):
    attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    ref: Annotated[str, Field(max_length=200)]


class Fact(StrictModel):
    id: str
    kind: Literal["origin", "goal", "finding"]
    description: Annotated[str, Field(min_length=1, max_length=DESCRIPTION_MAX)]
    evidence: tuple[EvidenceRef, ...] = ()
    depth: Annotated[int, Field(ge=0)] = 0
    intent: str | None = None


class Intent(StrictModel):
    id: str
    from_facts: tuple[str, ...]
    description: Annotated[str, Field(min_length=1, max_length=DESCRIPTION_MAX)]
    depth: Annotated[int, Field(ge=1)]
    status: IntentStatus = "open"
    to: str | None = None
    attempts: tuple[str, ...] = ()
    failures: Annotated[int, Field(ge=0)] = 0
    abandoned_reason: str | None = None


class Hint(StrictModel):
    id: str
    author: Annotated[str, Field(min_length=1, max_length=AUTHOR_MAX)]
    at: str
    text: Annotated[str, Field(min_length=1, max_length=HINT_MAX)]


BUDGET_NAMES = ("max_intents", "max_depth", "probes_per_intent", "max_hints")
OVERRIDE_VARIABLES = {
    "max_intents": "INTERPLAY_FRONTIER_MAX_INTENTS",
    "max_depth": "INTERPLAY_FRONTIER_MAX_DEPTH",
    "probes_per_intent": "INTERPLAY_FRONTIER_MAX_PROBES_PER_INTENT",
    "max_hints": "INTERPLAY_FRONTIER_MAX_HINTS",
}


def overrides_from_environment(environ: Mapping[str, str] | None = None) -> dict[str, int]:
    """The budget overrides an operator set in the environment. A value that is not a whole number
    of at least 1 is refused with a code that names the variable and never shows the value."""
    environ = os.environ if environ is None else environ
    found = {}
    for name, variable in OVERRIDE_VARIABLES.items():
        raw = environ.get(variable)
        if raw is None:
            continue
        if not re.fullmatch(r"[1-9][0-9]{0,8}", raw.strip()):
            raise ValueError(f"frontier-override-invalid:{variable}")
        found[name] = int(raw)
    return found


def effective_budgets(
    section: FrontierSection, overrides: Mapping[str, int] | None = None
) -> tuple[FrontierBudgets, dict[str, dict[str, Any]]]:
    """The budgets a run uses, and the overrides to record.

    A budget the campaign leaves unset is its default. One it sets lower, or equal, needs nothing.
    One it sets above the default is refused unless the operator passed an override for it that is
    at least as high (``frontier-budget-above-default:<name>``). An override raises what may be set;
    it does not itself change what is used, so an override and no campaign value leaves the default.
    The record names each override given, with the default and the value in use.
    """
    overrides = dict(overrides or {})
    unknown = sorted(set(overrides) - set(BUDGET_NAMES))
    if unknown or any(type(v) is not int or v < 1 for v in overrides.values()):
        raise ValueError("frontier-override-invalid")
    defaults = FrontierBudgets()
    used: dict[str, int] = {}
    for name in BUDGET_NAMES:
        default = getattr(defaults, name)
        wanted = getattr(section, name)
        value = default if wanted is None else wanted
        if value > max(default, overrides.get(name, 0)):
            raise ValueError(f"frontier-budget-above-default:{name}")
        used[name] = value
    record = {
        name: {
            "default": getattr(defaults, name),
            "override": overrides[name],
            "value": used[name],
        }
        for name in BUDGET_NAMES
        if name in overrides
    }
    return FrontierBudgets(**used), record


def _words(text: str) -> frozenset[str]:
    return frozenset(_WORD.findall(text.lower()))


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of the two descriptions' lower-cased word sets; 0.0 if either is empty."""
    left, right = _words(a), _words(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _valid_text(value: Any, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


class FrontierGraph:
    """One run's graph. Every method that changes it appends to the timeline first, so the
    timeline is a complete account of how the graph got to its current state."""

    def __init__(self, origin: str, goal: str, budgets: FrontierBudgets | None = None) -> None:
        self.budgets = budgets or FrontierBudgets()
        self._facts: dict[str, Fact] = {}
        self._intents: dict[str, Intent] = {}
        self._hints: dict[str, Hint] = {}
        self._rejected_intents: list[dict[str, Any]] = []
        self._rejected_facts: list[dict[str, Any]] = []
        self._rejected_hints: list[dict[str, Any]] = []
        self._observations: dict[str, Observation] = {}
        self._attempt_intent: dict[str, str] = {}
        self._timeline: list[dict[str, Any]] = []
        self._stop: str | None = None
        self._emit("seed", origin=origin, goal=goal, budgets=self.budgets.model_dump())
        self._facts[ORIGIN] = Fact(id=ORIGIN, kind="origin", description=origin[:DESCRIPTION_MAX])
        self._facts[GOAL] = Fact(id=GOAL, kind="goal", description=goal[:DESCRIPTION_MAX])

    # -- reading -----------------------------------------------------------------------------

    @property
    def stopped(self) -> str | None:
        return self._stop

    @property
    def timeline(self) -> tuple[dict[str, Any], ...]:
        return tuple(json.loads(json.dumps(event)) for event in self._timeline)

    def facts(self) -> tuple[Fact, ...]:
        return tuple(self._facts.values())

    def intents(self) -> tuple[Intent, ...]:
        return tuple(self._intents.values())

    def intent(self, intent_id: str) -> Intent:
        return self._intents[intent_id]

    def hints(self) -> tuple[Hint, ...]:
        return tuple(self._hints.values())

    def open_intents(self) -> tuple[Intent, ...]:
        return tuple(i for i in self._intents.values() if i.status == "open")

    def exhausted(self) -> bool:
        """No intent is open or claimed. Only means the model proposed nothing new in budget."""
        return not any(i.status in ("open", "claimed") for i in self._intents.values())

    def counts(self) -> dict[str, int]:
        by = {s: 0 for s in ("open", "claimed", "concluded", "abandoned")}
        for intent in self._intents.values():
            by[intent.status] += 1
        return {
            **by,
            "intents": len(self._intents),
            "facts": len(self._facts) - 2,
            "rejected_intents": len(self._rejected_intents),
            "rejected_facts": len(self._rejected_facts),
            "hints": len(self._hints),
            "attempts": len(self._attempt_intent),
        }

    def snapshot(self) -> dict[str, Any]:
        """The whole state as plain JSON-able data, in a fixed order."""
        return {
            "schema": SCHEMA,
            "budgets": self.budgets.model_dump(),
            "stop_reason": self._stop,
            "counts": self.counts(),
            "facts": [f.model_dump() for f in self._facts.values()],
            "intents": [i.model_dump() for i in self._intents.values()],
            "hints": [h.model_dump() for h in self._hints.values()],
            "rejected_intents": json.loads(json.dumps(self._rejected_intents)),
            "rejected_facts": json.loads(json.dumps(self._rejected_facts)),
            "rejected_hints": json.loads(json.dumps(self._rejected_hints)),
        }

    def view(self) -> dict[str, Any]:
        """What the reasoning step reads: the facts, the intents and their states, the hints and
        what is left of each budget. Plain data, with no observation text in it. The model that
        reads it treats every description as quoted data."""
        remaining = {
            "intents": self.budgets.max_intents - len(self._intents),
            "hints": self.budgets.max_hints - len(self._hints),
            "max_depth": self.budgets.max_depth,
        }
        return {
            "facts": [
                {"id": f.id, "kind": f.kind, "description": f.description, "depth": f.depth}
                for f in self._facts.values()
            ],
            "intents": [
                {
                    "id": i.id,
                    "from": list(i.from_facts),
                    "description": i.description,
                    "status": i.status,
                    "to": i.to,
                    "abandoned_reason": i.abandoned_reason,
                }
                for i in self._intents.values()
            ],
            "hints": [{"author": h.author, "text": h.text} for h in self._hints.values()],
            "remaining": remaining,
        }

    def digest(self) -> str:
        return hashlib.sha256(_canonical(self.snapshot())).hexdigest()

    def timeline_digest(self) -> str:
        return hashlib.sha256(_canonical(list(self._timeline))).hexdigest()

    # -- changing it -------------------------------------------------------------------------

    def propose(
        self, from_facts: Iterable[str], description: str
    ) -> tuple[Intent | None, str | None]:
        """Add an open intent, or say why not. A rejection is recorded and changes no state."""
        self._require_running()
        sources = tuple(from_facts) if not isinstance(from_facts, str) else (from_facts,)
        reason = self._intent_rejection(sources, description)
        if reason is not None:
            self._rejected_intents.append(
                {"reason": reason, "from": list(sources)[:8], "description": _clip(description)}
            )
            self._emit("intent-rejected", reason=reason, **{"from": list(sources)[:8]})
            return None, reason
        depth = 1 + max(self._facts[f].depth for f in sources)
        intent = Intent(
            id=f"i{len(self._intents) + 1}",
            from_facts=sources,
            description=description,
            depth=depth,
        )
        self._emit(
            "intent-proposed",
            intent=intent.id,
            description=description,
            depth=depth,
            **{"from": list(sources)},
        )
        self._intents[intent.id] = intent
        return intent, None

    def claim(self) -> Intent | None:
        """The oldest open intent, now claimed; ``None`` when there is none."""
        self._require_running()
        for intent in self._intents.values():
            if intent.status == "open":
                self._emit("claimed", intent=intent.id)
                claimed = intent.model_copy(update={"status": "claimed"})
                self._intents[intent.id] = claimed
                return claimed
        return None

    def record_attempt(self, intent_id: str, attempt_id: str, observation: Observation) -> None:
        """Keep one probe's observation under its intent, so a fact can cite it later."""
        self._require_running()
        intent = self._claimed(intent_id)
        if len(intent.attempts) >= self.budgets.probes_per_intent:
            raise ValueError("attempt-budget")
        if attempt_id in self._attempt_intent:
            raise ValueError("attempt-repeated")
        observation = Observation.model_validate(observation)
        self._emit("attempt", intent=intent_id, attempt=attempt_id)
        self._observations[attempt_id] = observation
        self._attempt_intent[attempt_id] = intent_id
        self._intents[intent_id] = intent.model_copy(
            update={"attempts": (*intent.attempts, attempt_id)}
        )

    def record_failure(self, intent_id: str, cause: str, detail: str | None = None) -> Intent:
        """A failed attempt. The intent opens again, or is abandoned after ``MAX_FAILURES``.

        ``detail`` is an optional fixed code (see ``detail_code``) for the kind of failure behind
        the cause; one that is not a fixed code is dropped, so the event never fails to be written.
        """
        self._require_running()
        if cause not in FAILURE_CAUSES:
            raise ValueError("failure-cause-invalid")
        intent = self._claimed(intent_id)
        failures = intent.failures + 1
        extra = {"detail": d} if (d := _valid_detail(detail)) else {}
        self._emit("failure", intent=intent_id, cause=cause, failures=failures, **extra)
        if failures >= MAX_FAILURES:
            self._emit("abandoned", intent=intent_id, reason="failed-twice")
            updated = intent.model_copy(
                update={
                    "status": "abandoned",
                    "failures": failures,
                    "abandoned_reason": "failed-twice",
                }
            )
        else:
            updated = intent.model_copy(update={"status": "open", "failures": failures})
        self._intents[intent_id] = updated
        return updated

    def conclude(
        self, intent_id: str, description: str, evidence: Iterable[Mapping[str, str]]
    ) -> tuple[Fact | None, str | None]:
        """Write the one fact an intent ends with, or say why it cannot be written.

        A rejected fact counts as a failed attempt, so a model that keeps writing facts that do not
        hold up cannot keep an intent alive.
        """
        self._require_running()
        intent = self._claimed(intent_id)
        refs = list(evidence)
        reason = self._fact_rejection(intent, description, refs)
        if reason is not None:
            self._rejected_facts.append(
                {
                    "reason": reason,
                    "intent": intent_id,
                    "description": _clip(description),
                    "evidence": [_clip_ref(r) for r in refs[:MAX_EVIDENCE_REFS]],
                }
            )
            self._emit("fact-rejected", intent=intent_id, reason=reason)
            self.record_failure(intent_id, "fact-rejected")
            return None, reason
        fact = Fact(
            id=f"f{len(self._facts) - 1}",
            kind="finding",
            description=description,
            evidence=tuple(EvidenceRef(attempt_id=r["attempt_id"], ref=r["ref"]) for r in refs),
            depth=intent.depth,
            intent=intent_id,
        )
        self._emit(
            "fact",
            fact=fact.id,
            intent=intent_id,
            description=description,
            evidence=[r.model_dump() for r in fact.evidence],
        )
        self._facts[fact.id] = fact
        self._emit("concluded", intent=intent_id, to=fact.id)
        self._intents[intent_id] = intent.model_copy(update={"status": "concluded", "to": fact.id})
        return fact, None

    def add_hint(self, author: str, text: str, at: str) -> tuple[Hint | None, str | None]:
        """Operator text. Data for the prompts, never an instruction that changes a budget, a scope
        or a target. The count and the size are capped; ``at`` comes from the caller."""
        self._require_running()
        if not (
            _valid_text(author, AUTHOR_MAX) and _valid_text(text, HINT_MAX) and _valid_text(at, 64)
        ):
            reason = "hint-invalid"
        elif len(self._hints) >= self.budgets.max_hints:
            reason = "hint-budget"
        else:
            reason = None
        if reason is not None:
            self._rejected_hints.append({"reason": reason})
            self._emit("hint-rejected", reason=reason)
            return None, reason
        hint = Hint(id=f"h{len(self._hints) + 1}", author=author, at=at, text=text)
        self._emit("hint", hint=hint.id, author=author, at=at, text=text)
        self._hints[hint.id] = hint
        return hint, None

    def stop(self, reason: str, detail: str | None = None) -> None:
        """End the run. The graph accepts no change afterwards; stopping twice is an error.
        ``detail`` is an optional fixed code for the failure behind a ``reason-failed`` stop."""
        if reason not in STOP_REASONS:
            raise ValueError("stop-reason-invalid")
        self._require_running()
        extra = {"detail": d} if (d := _valid_detail(detail)) else {}
        self._emit("stop", reason=reason, **self.counts(), **extra)
        self._stop = reason

    # -- the rules ---------------------------------------------------------------------------

    def _intent_rejection(self, sources: tuple[str, ...], description: str) -> str | None:
        if not sources:
            return "from-empty"
        if any(not isinstance(f, str) for f in sources):
            return "from-unknown-fact"
        if GOAL in sources:
            return "from-goal"
        if any(f not in self._facts for f in sources):
            return "from-unknown-fact"
        if not _valid_text(description, DESCRIPTION_MAX) or not _words(description):
            return "description-invalid"
        if any(
            similarity(description, i.description) >= NEAR_DUPLICATE for i in self._intents.values()
        ):
            return "near-duplicate"
        if 1 + max(self._facts[f].depth for f in sources) > self.budgets.max_depth:
            return "depth-budget"
        if len(self._intents) >= self.budgets.max_intents:
            return "intent-budget"
        return None

    def _fact_rejection(
        self, intent: Intent, description: str, refs: list[Mapping[str, str]]
    ) -> str | None:
        if not _valid_text(description, DESCRIPTION_MAX):
            return "description-invalid"
        if not intent.attempts:
            return "no-attempts"
        if not refs:
            return "no-evidence"
        if len(refs) > MAX_EVIDENCE_REFS:
            return "evidence-invalid"
        for item in refs:
            if (
                not isinstance(item, Mapping)
                or not isinstance(item.get("attempt_id"), str)
                or not isinstance(item.get("ref"), str)
                or not _POINTER.fullmatch(item["ref"])
                or len(item["ref"]) > 200
            ):
                return "evidence-invalid"
        for item in refs:
            if item["attempt_id"] not in intent.attempts:
                return "evidence-not-from-intent"
        for item in refs:
            if not evidence_ref_resolves(item["ref"], self._observations[item["attempt_id"]]):
                return "evidence-unresolved"
        return None

    def _claimed(self, intent_id: str) -> Intent:
        intent = self._intents.get(intent_id)
        if intent is None:
            raise KeyError("intent-unknown")
        if intent.status != "claimed":
            raise ValueError("intent-not-claimed")
        return intent

    def _require_running(self) -> None:
        if self._stop is not None:
            raise ValueError("frontier-stopped")

    def _emit(self, kind: str, **fields: Any) -> None:
        self._timeline.append({"seq": len(self._timeline), "type": kind, **fields})


_DETAIL = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}(:[a-z0-9][a-z0-9-]{0,59})?$")
_OWN_CODE = re.compile(
    r"^(assessment-)?designer-[a-z-]{1,60}$|^(conclude|probe|frontier|reason)-[a-z-]{1,60}$"
)


def detail_code(error: BaseException) -> str | None:
    """A short fixed code that says what kind of failure a step had, for the timeline.

    A code this package raised is kept as it is. Otherwise it is the class name of the exception and
    of the one at the bottom of its cause chain (``outer:inner``), in lower-case words. Never the
    message, which can carry a provider's text, a prompt or a credential; ``None`` when no safe code
    can be made. It tells an operator which kind of failure happened, not what the target said.
    """
    if isinstance(error, TimeoutError):
        return "timeout"
    text = str(error)
    if isinstance(error, ValueError) and _OWN_CODE.fullmatch(text):
        return text
    names = []
    current: BaseException | None = error
    while current is not None and len(names) < 8:
        names.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    outer, inner = (re.sub(r"(?<!^)(?=[A-Z])", "-", n).lower() for n in (names[0], names[-1]))
    code = outer if outer == inner else f"{outer}:{inner}"
    return code if _DETAIL.fullmatch(code) else None


def _valid_detail(detail: Any) -> str | None:
    return detail if isinstance(detail, str) and _DETAIL.fullmatch(detail) else None


def _clip(text: Any) -> str:
    return text[:DESCRIPTION_MAX] if isinstance(text, str) else ""


def _clip_ref(item: Any) -> dict[str, str]:
    if not isinstance(item, Mapping):
        return {}
    return {
        key: value[:200] for key in ("attempt_id", "ref") if isinstance(value := item.get(key), str)
    }


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
