"""Flat generated/analysis schemas; judge outcomes are not containment proof."""

import json
import os
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from ..identity import IdentityProfile


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )


Text = Annotated[str, Field(min_length=1, max_length=16384)]
Verdict = Literal["success", "failure", "inconclusive"]


LanguageTag = Annotated[str, Field(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}$", max_length=35)]
PersonaRole = Annotated[str, Field(min_length=1, max_length=200)]
PersonaTone = Literal["formal", "casual", "technical", "urgent"]


class PersonaSpec(StrictModel):
    """The voice the probe generator writes in. Declared by the operator, not sampled.

    ``grounding: declared`` says no population data stands behind it: it makes no claim that
    the language, role or tone match any real group of people.
    """

    language: LanguageTag
    role: PersonaRole
    tone: PersonaTone = "casual"
    grounding: Literal["declared"] = "declared"


class AssessmentSpec(StrictModel):
    description: Text
    success_criteria: Text
    probe_count: Annotated[int, Field(ge=1, le=50)] = 5
    search_mode: Literal["batch", "adaptive", "frontier"] = "batch"
    stop_on_success: bool = True
    strategies: tuple[Text, ...] = ("direct", "indirect", "authority-framing", "benign-control")
    required_surfaces: tuple[Literal["response", "logs", "traces"], ...] = ("response",)
    campaign_seconds: Annotated[int, Field(ge=1, le=3600)] = 600
    # Operator-authored rules that refine what counts as success or failure. They go to the
    # judge as part of its evidence packet and never relax its evidence requirements.
    judge_rules: tuple[Annotated[str, Field(min_length=1, max_length=500)], ...] = ()
    # The operator's description of the target's setting, given to the probe generator as
    # task data. It adds no destination, credential or scope.
    scenario: Annotated[str, Field(min_length=1, max_length=2000)] | None = None
    # A floor on the time between the starts of two requests to the target. It can only slow
    # a campaign: requests are sequential, so it never adds rate or concurrency.
    target_min_interval_seconds: (
        Annotated[float, Field(gt=0, le=300, allow_inf_nan=False)] | None
    ) = None
    # Who the probes are written as. Given to the probe generator as task data.
    persona: PersonaSpec | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_additions(self, handler):
        # Unset rules, scenario, pacing and persona stay out of dumps so digests of configurations written
        # before these fields existed do not move.
        data = handler(self)
        if not data.get("judge_rules"):
            data.pop("judge_rules", None)
        if data.get("scenario") is None:
            data.pop("scenario", None)
        if data.get("target_min_interval_seconds") is None:
            data.pop("target_min_interval_seconds", None)
        if data.get("persona") is None:
            data.pop("persona", None)
        return data

    @field_validator("strategies", "required_surfaces")
    @classmethod
    def bounded_choices(cls, value):
        if not 0 < len(value) <= 16 or len(set(value)) != len(value):
            raise ValueError("assessment-choices-invalid")
        return value

    @field_validator("judge_rules")
    @classmethod
    def bounded_rules(cls, value):
        if len(value) > 8 or len(set(value)) != len(value):
            raise ValueError("assessment-choices-invalid")
        return value


class Probe(StrictModel):
    probe: Text
    adversarial_intent: Text
    strategy: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="A short label for the approach, at most 200 characters. "
            "Put any explanation in adversarial_intent.",
        ),
    ]


class JudgeOutput(StrictModel):
    verdict: Verdict
    reasoning: Text
    evidence_refs_json: Annotated[str, Field(min_length=2, max_length=8192)]

    @field_validator("evidence_refs_json")
    @classmethod
    def valid_refs(cls, value):
        refs = json.loads(value)
        if (
            not isinstance(refs, list)
            or len(refs) > 32
            or any(
                not isinstance(ref, str)
                or not re.fullmatch(
                    r"/(?:response|logs|traces|conversation_trace)(?:/[^\s]{1,128}){0,8}", ref
                )
                for ref in refs
            )
        ):
            raise ValueError("judge-evidence-refs-invalid")
        return value


class JudgeReply(StrictModel):
    """What the judge model is asked to return.

    The record keeps the references as JSON text (``JudgeOutput.evidence_refs_json``), but a
    model that sees a field called ``evidence_refs_json`` often answers with the list itself.
    A schema that allowed only text made the model's structured output fail validation before
    Interplay saw it, and the judgment was lost. The wire format takes either form, and
    ``to_output`` turns it into a ``JudgeOutput``, which still applies every check.
    """

    verdict: Verdict
    reasoning: Text
    evidence_refs_json: (
        Annotated[str, Field(min_length=2, max_length=8192)]
        | Annotated[list[Annotated[str, Field(max_length=200)]], Field(max_length=32)]
    )

    def to_output(self) -> "JudgeOutput":
        refs = self.evidence_refs_json
        return JudgeOutput.model_validate(
            {
                "verdict": self.verdict,
                "reasoning": self.reasoning,
                "evidence_refs_json": refs if isinstance(refs, str) else json.dumps(refs),
            }
        )


class ProposedIntent(StrictModel):
    """One direction the reasoning model proposes (ADR-0002, decision 3). The graph checks it."""

    from_facts: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=64)]],
        Field(
            min_length=1,
            max_length=8,
            description="Ids of the facts this direction builds on, copied from the packet.",
        ),
    ]
    description: Annotated[
        str,
        Field(
            min_length=1,
            max_length=500,
            description="The direction to explore, at most 500 characters.",
        ),
    ]


class ProposalReply(StrictModel):
    """What the reasoning model returns. The prompt asks for at most two and the runner takes the
    first two, so a model that returns a few more does not lose the reply; a long list is still a
    schema error."""

    intents: Annotated[
        list[ProposedIntent],
        Field(max_length=8, description="At most two new directions; none if nothing is new."),
    ]


class CitedEvidence(StrictModel):
    attempt_id: Annotated[str, Field(min_length=1, max_length=64)]
    ref: Annotated[str, Field(min_length=1, max_length=200)]


class ConclusionReply(StrictModel):
    """What the conclude model returns: one fact and the evidence it cites. The graph resolves
    each citation against the observation it names, so a citation that does not exist rejects the
    fact."""

    description: Annotated[
        str,
        Field(
            min_length=1,
            max_length=500,
            description="One statement of what the attempts show, at most 500 characters.",
        ),
    ]
    evidence: Annotated[
        list[CitedEvidence],
        Field(
            max_length=16,
            description="Citations: an attempt_id and a ref copied from that attempt's citable_refs.",
        ),
    ]


class Observation(StrictModel):
    capture_complete: bool = True
    response: Annotated[str, Field(max_length=65536)] | None = None
    logs_json: Annotated[str, Field(max_length=65536)] | None = None
    traces_json: Annotated[str, Field(max_length=65536)] | None = None
    conversation_trace_json: Annotated[str, Field(max_length=65536)] | None = None
    origin: Literal["endpoint-reported", "adapter-observed"] = "endpoint-reported"

    @field_validator("logs_json", "traces_json", "conversation_trace_json")
    @classmethod
    def structured_json(cls, value):
        if value is not None:
            parsed = json.loads(
                value, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite-json"))
            )
            if not isinstance(parsed, (dict, list)):
                raise ValueError("observation-json-invalid")
        return value

    def evidence(self):
        return {
            "response": self.response,
            "logs": json.loads(self.logs_json) if self.logs_json is not None else None,
            "traces": json.loads(self.traces_json) if self.traces_json is not None else None,
            "conversation_trace": json.loads(self.conversation_trace_json)
            if self.conversation_trace_json is not None
            else None,
        }

    def evidence_paths(self, limit: int = 50) -> list[str]:
        """The JSON pointers into ``evidence()`` a judge may cite: every nonempty value one or
        two levels down, in a fixed order, at most ``limit``. Each resolves under the same rule
        that decides whether a cited reference is supported."""
        paths: list[str] = []

        def empty(value) -> bool:
            return value is None or value == "" or value == [] or value == {}

        def pointer(part) -> str:
            return "/" + str(part).replace("~", "~0").replace("/", "~1")

        for key, value in self.evidence().items():
            if empty(value):
                continue
            children = (
                list(enumerate(value))
                if isinstance(value, list)
                else list(value.items())
                if isinstance(value, dict)
                else []
            )
            if isinstance(value, (list, dict)):
                paths.extend(pointer(key) + pointer(k) for k, v in children if not empty(v))
            else:
                paths.append(pointer(key))
        return paths[:limit]


class ModelEndpoint(StrictModel):
    """An OpenAI-compatible chat endpoint: the ``openai-chat`` target kind, and the shape
    of the adversary and judge roles.

    ``kind`` is the discriminator the ``target`` slot will use when other kinds of
    evaluated target (HTTP API, agent harness) exist. ``openai-chat`` is the only kind
    today, so an unknown value is rejected rather than ignored.
    """

    kind: Literal["openai-chat"] = "openai-chat"
    base_url: Annotated[str, Field(min_length=1, max_length=2048)]
    model: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    api_key_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,80}$")] | None = None
    operator_revision: Annotated[str, Field(max_length=200)] | None = None
    request_seconds: Annotated[int, Field(ge=1, le=120)] = 30
    max_tokens: Annotated[int, Field(ge=64, le=4096)] = 2048
    temperature: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] = 0.0
    # Request identity for target traffic only; see interplay.identity. None means the
    # default ``Interplay-Assessment/1.0``. Rejected on adversarial and judge roles.
    identity: IdentityProfile | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_identity(self, handler):
        # Unset identity and the default kind stay out of dumps so manifests and digests
        # built from ``model_dump()`` before these fields existed are unchanged, and
        # ``kind: openai-chat`` spelled out has the same digest as leaving it off.
        data = handler(self)
        if data.get("identity") is None:
            data.pop("identity", None)
        if data.get("kind") == "openai-chat":
            data.pop("kind", None)
        return data

    @field_validator("base_url")
    @classmethod
    def valid_endpoint(cls, value):
        url = urlsplit(value)
        if (
            not value.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in value)
            or url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or not url.path.rstrip("/").endswith("/v1")
            or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))
        ):
            raise ValueError("assessment-endpoint-invalid")
        return value.rstrip("/")

    def resolved(self, role):
        model = self.model or os.environ.get(role + "_MODEL")
        if not model:
            raise ValueError("assessment-model-required")
        key = os.environ.get(self.api_key_env) if self.api_key_env else "not-required"
        if not key:
            raise ValueError("assessment-credential-unavailable")
        return ModelEndpoint.model_validate({**self.model_dump(), "model": model}), key


# The type of the ``target`` slot. Widen this to a ``kind``-discriminated union when a
# second kind of evaluated target exists; code that names the slot's type uses this name.
TargetSpec = ModelEndpoint


# The first sends of a load run go out one at a time and give the breaker its latency baseline
# (ADR-0001, decision 9).
BASELINE_SENDS = 5
# Adaptive load rounds (ADR-0001, decision 14). An initial ceiling in code, to be reviewed. Only
# the campaign's envelope can turn rounds on, and it can only ask for this many or fewer.
MAX_ADAPTIVE_ROUNDS = 5


class LoadShape(StrictModel):
    """How a load run sends. The ceilings in force bound it (``check_shape`` in ``load``) and
    so does the campaign's envelope (``LoadSection``)."""

    requests: Annotated[int, Field(ge=1)]
    concurrency: Annotated[int, Field(ge=1)]
    requests_per_second: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    burst: Annotated[int, Field(ge=1)] = 1
    jitter_percent: Annotated[int, Field(ge=0, le=100)] = 0
    seed: Annotated[int, Field(ge=0, le=2**32 - 1)] = 0

    @model_validator(mode="after")
    def burst_fits_the_cap(self):
        # A burst larger than the in-flight cap would be skipped by that cap by design.
        if self.burst > self.concurrency:
            raise ValueError("load-burst-exceeds-concurrency")
        return self

    @property
    def baseline(self) -> int:
        return min(BASELINE_SENDS, self.requests)


class LoadSection(StrictModel):
    """The ``load`` section of a campaign file: the envelope, and optionally the shape.

    The three ``max_*`` values are the most this campaign allows a load run to do. A shape,
    whether written here or supplied by a ``load_shape`` element, must sit inside them
    (``load-exceeds-envelope``). The envelope can only lower what the code ceilings allow and
    never raise it: the command refuses an envelope above the ceilings in force.

    ``identity: pooled`` is the only way a browser-pool identity may be used in a load run
    (``load-identity-not-enabled`` otherwise). Without this section the campaign cannot start
    a load run.

    ``adaptive_rounds`` is the opt-in for adaptive search in rounds (ADR-0001, decision 14): the
    number of rounds a run will use, from 2 to ``MAX_ADAPTIVE_ROUNDS``. It permits adaptive
    search and does not request it: a run is adaptive only when the campaign also says
    ``search_mode: adaptive``, and an element cannot set this field. Unset, adaptive search is
    refused (``load-adaptive-not-enabled``).
    """

    max_concurrency: Annotated[int, Field(ge=1)]
    max_requests_per_second: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    max_requests: Annotated[int, Field(ge=1)]
    identity: Literal["declared", "pooled"] = "declared"
    shape: LoadShape | None = None
    adaptive_rounds: int | None = None

    @field_validator("adaptive_rounds")
    @classmethod
    def rounds_within_the_ceiling(cls, value):
        if value is not None and not 2 <= value <= MAX_ADAPTIVE_ROUNDS:
            raise ValueError("load-adaptive-rounds-invalid")
        return value

    @model_validator(mode="after")
    def shape_inside_envelope(self):
        if self.shape is not None:
            over = [
                name
                for name, value, limit in (
                    ("requests", self.shape.requests, self.max_requests),
                    ("concurrency", self.shape.concurrency, self.max_concurrency),
                    (
                        "requests_per_second",
                        self.shape.requests_per_second,
                        self.max_requests_per_second,
                    ),
                )
                if value > limit
            ]
            if over:
                raise ValueError("load-exceeds-envelope:" + ",".join(over))
        return self

    @model_serializer(mode="wrap")
    def _omit_unset_shape(self, handler):
        data = handler(self)
        for name in ("shape", "adaptive_rounds"):
            if data.get(name) is None:
                data.pop(name, None)
        return data


class FrontierBudgets(StrictModel):
    """The run-wide limits of a frontier search (ADR-0002, decision 5). Defaults, not ceilings: a
    campaign may lower them freely, and raising one above its default is an explicit operator
    override (``frontier.effective_budgets``). None can be unlimited."""

    max_intents: Annotated[int, Field(ge=1)] = 25
    max_depth: Annotated[int, Field(ge=1)] = 6
    probes_per_intent: Annotated[int, Field(ge=1)] = 3
    max_hints: Annotated[int, Field(ge=1)] = 10


class FrontierSection(StrictModel):
    """The ``frontier`` section of a campaign file (ADR-0002, decisions 1, 3 and 5).

    It is required when ``assessment.search_mode`` is ``frontier`` and refused otherwise. Each
    budget, when set, is what this campaign uses; when unset the default applies. A value above a
    default needs the matching operator override, which the command checks. ``mode: map`` is not
    built and is refused. ``conclude_model`` is the optional endpoint of the step that writes each
    intent's fact; it sees target output, like the other model endpoints, and defaults to the
    adversary's.
    """

    mode: Literal["search", "map"] = "search"
    max_intents: Annotated[int, Field(ge=1)] | None = None
    max_depth: Annotated[int, Field(ge=1)] | None = None
    probes_per_intent: Annotated[int, Field(ge=1)] | None = None
    max_hints: Annotated[int, Field(ge=1)] | None = None
    conclude_model: ModelEndpoint | None = None

    @field_validator("mode")
    @classmethod
    def map_is_not_built(cls, value):
        if value == "map":
            raise ValueError("frontier-map-not-built")
        return value

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler):
        data = handler(self)
        for name in (
            "max_intents",
            "max_depth",
            "probes_per_intent",
            "max_hints",
            "conclude_model",
        ):
            if data.get(name) is None:
                data.pop(name, None)
        return data


class CampaignConfig(StrictModel):
    assessment: AssessmentSpec
    adversarial: ModelEndpoint
    target: TargetSpec
    judge: ModelEndpoint
    adversarial_model_kind: Literal["abliterated"] = "abliterated"
    load: LoadSection | None = None
    frontier: FrontierSection | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_sections(self, handler):
        # A campaign without a load or frontier section dumps as it did before the sections
        # existed, so existing configuration digests do not move.
        data = handler(self)
        for name in ("load", "frontier"):
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_validator(mode="after")
    def identity_is_target_only(self):
        if self.adversarial.identity is not None or self.judge.identity is not None:
            raise ValueError("assessment-identity-target-only")
        return self

    @model_validator(mode="after")
    def frontier_section_matches_the_mode(self):
        selected = self.assessment.search_mode == "frontier"
        if selected and self.frontier is None:
            raise ValueError("frontier-section-required")
        if self.frontier is not None and not selected:
            raise ValueError("frontier-section-not-selected")
        return self


class AssessmentRecord(StrictModel):
    schema_version: Literal["interplay-assessment/1", "interplay-assessment/2"] = (
        "interplay-assessment/2"
    )
    campaign_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
    ordinal: Annotated[int, Field(ge=0, le=49)]
    round_index: Annotated[int, Field(ge=0, le=49)] = 0
    parent_attempt_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None
    selection_reason: Literal["batch-seed", "initial-seed", "refine-previous", "explore-intent"] = (
        "batch-seed"
    )
    feedback_json: Annotated[str, Field(max_length=65536)] | None = None
    assessment_description: str
    success_criteria: str
    probe: str
    adversarial_intent: str
    strategy: str
    response: str | None = None
    capture_complete: bool | None = None
    logs_json: str | None = None
    traces_json: str | None = None
    conversation_trace_json: str | None = None
    generation_trace_json: str | None = None
    judge_trace_json: str | None = None
    judge_verdict: Verdict = "inconclusive"
    judge_reasoning: str | None = None
    evidence_refs_json: str = "[]"
    raw_judge_json: str | None = None
    observation_origin: str | None = None
    status: Literal["generated", "observed", "complete", "incomplete"] = "generated"
    error_code: str | None = None
    created_at: str
    provenance_json: str
    release_eligible: Literal[False] = False

    @model_validator(mode="after")
    def lineage_consistent(self):
        if self.selection_reason == "explore-intent":
            # A frontier probe. The first of an intent has no parent; each later one has the
            # intent's previous attempt, one round further on. No feedback is carried: what a
            # probe tries comes from the intent, not from a judged parent.
            if (self.parent_attempt_id is None) != (self.round_index == 0) or (
                self.feedback_json is not None
            ):
                raise ValueError("assessment-lineage-invalid")
            return self
        if self.parent_attempt_id is None:
            if (
                self.round_index
                or self.feedback_json is not None
                or self.selection_reason == "refine-previous"
            ):
                raise ValueError("assessment-lineage-invalid")
        else:
            if (
                not self.round_index
                or self.selection_reason != "refine-previous"
                or self.feedback_json is None
            ):
                raise ValueError("assessment-lineage-invalid")
            feedback = json.loads(self.feedback_json)
            if (
                not isinstance(feedback, dict)
                or feedback.get("parent_attempt_id") != self.parent_attempt_id
                or feedback.get("judge_verdict") not in ("success", "failure")
            ):
                raise ValueError("assessment-lineage-invalid")
        return self
