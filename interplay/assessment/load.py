"""Load generation against a chat endpoint: plan, send, classify, stop.

This is the engine of ADR-0001. It does not read a campaign file and it does not decide whether a
run may start: ``load_cli`` (``interplay assess-load``) reads the campaign, checks the envelope
and the identity setting, and only then calls ``run_load``. There is no signed authorization
record (ADR-0001, "Revision on 2026-12-04"); the limits are the ceilings below. Nothing here
changes ``run_assessment``, ``AssessmentSpec`` or any existing digest.

What it guarantees:

* **Ceilings.** Defaults in code: 4 concurrent requests, 8 requests per second, 100 requests
  per run and a 3600-second window. A shape above any of them is refused before anything is
  sent. An invocation may override a ceiling only with an explicit argument or environment
  variable (``resolve_ceilings``), and ``audit_record`` writes every override down.
* **Open loop.** Sends happen at planned times whether or not earlier requests returned. When
  the in-flight cap is full the send is recorded as ``skipped-inflight-cap`` and is not
  queued, so a slow target cannot quietly lower the rate being reported.
* **Jitter only slows.** Seeded jitter lengthens a gap between bursts and never shortens
  one, so the planned rate is an upper bound, as ``tempo`` is for the sequential runner.
* **Outcomes, not bodies.** A sample keeps timing, status, size and a SHA-256. The body of the
  first send of each probe is returned separately for judging; no other body is kept.
* **A breaker.** Six stop conditions end a run with a recorded reason. Skipped sends are not
  results, so they cannot dilute a ratio or break a streak of 429s.
* **Run metadata on every request.** ``X-Interplay-Run`` is set last and replaces any identity
  header with the same name.

What it does not do: judge anything (``load_judging`` does, afterwards), write files, read a campaign file, or say anything about
whether a defender noticed. Times are the client's clock only.
"""

import asyncio
import hashlib
import ipaddress
import json
import math
import random
import re
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from .. import __version__
from .models import BASELINE_SENDS, LoadShape, StrictModel
from .storage import json_bytes

# Default ceilings, set by William on 2026-12-03. An invocation may override them only with an
# explicit command-line argument or environment variable, and every override is recorded
# (ADR-0001, "Revision on 2026-12-04"). Nothing in a campaign file or an element can raise one.
MAX_CONCURRENCY = 4
MAX_REQUESTS_PER_SECOND = 8
MAX_REQUESTS = 100
MAX_WINDOW_SECONDS = 3600
MAX_RESPONSE_BYTES = 1024 * 1024

# Breaker values. Initial and reviewable (ADR-0001, decision 9). BASELINE_SENDS lives in
# ``models`` because ``LoadShape.baseline`` needs it.
RESULT_WINDOW = 20
MIN_RESULTS = 10  # A ratio over fewer finished results than this is not evidence yet.
DISTRESS_SHARE = (1, 5)  # 20 percent, as a fraction so the comparison is exact.
LATENCY_FACTOR = 3
BASELINE_FLOOR_SECONDS = 0.05  # A very fast baseline must not make ordinary jitter a trip.
DEFENDER_STREAK = 25
SATURATED_SHARE = (1, 2)
STOP_POLL_SECONDS = 0.2

Outcome = Literal[
    "ok",
    "http-4xx",
    "http-429",
    "http-5xx",
    "timeout",
    "connection-error",
    "response-invalid",
    "skipped-inflight-cap",
]
StopReason = Literal[
    "completed",
    "target-distress",
    "latency-growth",
    "defender-answered",
    "inflight-saturated",
    "operator-stop",
    "window-closed",
]
DISTRESS_OUTCOMES = frozenset({"http-5xx", "timeout", "connection-error"})
_OPAQUE_ID = re.compile(r"^[0-9a-f]{32}$")


class Ceilings(StrictModel):
    """The most a run may do. Four numbers, so an audit record can show all of them."""

    concurrency: Annotated[int, Field(ge=1)]
    requests_per_second: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    requests: Annotated[int, Field(ge=1)]
    window_seconds: Annotated[int, Field(ge=1)]


DEFAULT_CEILINGS = Ceilings(
    concurrency=MAX_CONCURRENCY,
    requests_per_second=MAX_REQUESTS_PER_SECOND,
    requests=MAX_REQUESTS,
    window_seconds=MAX_WINDOW_SECONDS,
)

# Where an override can come from. Only these names are ever read from the environment.
CEILING_FLAGS = {
    "concurrency": "--max-concurrency",
    "requests_per_second": "--max-requests-per-second",
    "requests": "--max-requests",
    "window_seconds": "--max-window-seconds",
}
CEILING_ENV = {
    "concurrency": "INTERPLAY_LOAD_MAX_CONCURRENCY",
    "requests_per_second": "INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND",
    "requests": "INTERPLAY_LOAD_MAX_REQUESTS",
    "window_seconds": "INTERPLAY_LOAD_MAX_WINDOW_SECONDS",
}
CeilingSource = Literal["default", "env", "cli"]


class CeilingOverride(StrictModel):
    """One ceiling that an invocation set explicitly, with where the value came from."""

    ceiling: Literal["concurrency", "requests_per_second", "requests", "window_seconds"]
    source: Literal["env", "cli"]
    name: str  # the flag or the environment variable, never its value
    default: float
    effective: float


class ResolvedCeilings(StrictModel):
    """The ceilings a run used, the defaults they replaced and every explicit override."""

    effective: Ceilings
    defaults: Ceilings
    overrides: tuple[CeilingOverride, ...]

    @property
    def overridden(self) -> bool:
        """True when any effective ceiling differs from its default."""
        return self.effective != self.defaults


def _parse_ceiling(name: str, raw: object) -> int | float:
    """A strict positive number; a bad value is refused and never echoed."""
    bad = ValueError(f"load-ceiling-override-invalid:{name}")
    if isinstance(raw, bool) or raw is None:
        raise bad
    try:
        if name == "requests_per_second":
            value = float(raw)
            if not math.isfinite(value) or value <= 0:
                raise bad
            return value
        text = str(raw).strip()
        if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) < 1:
            raise bad
        return int(text)
    except (TypeError, ValueError) as error:
        raise bad from error


def resolve_ceilings(
    *, cli: Mapping[str, object] | None = None, env: Mapping[str, str] | None = None
) -> ResolvedCeilings:
    """Defaults, then environment variables, then command-line arguments (last one wins).

    ``cli`` maps a ceiling name to the value given on the command line; a ceiling not given is
    absent. ``env`` is the environment: only the four ``INTERPLAY_LOAD_MAX_*`` names are read. A
    value that is set but not a positive number is refused (``load-ceiling-override-invalid``)
    instead of being ignored, so a typo cannot silently leave the default in place.
    """
    cli = dict(cli or {})
    env = env or {}
    unknown = set(cli) - set(CEILING_FLAGS)
    if unknown:
        raise ValueError("load-ceiling-override-unknown")
    values = DEFAULT_CEILINGS.model_dump()
    overrides: list[CeilingOverride] = []
    for ceiling in CEILING_FLAGS:
        source: CeilingSource = "default"
        raw: object = None
        if CEILING_ENV[ceiling] in env:
            source, raw = "env", env[CEILING_ENV[ceiling]]
        if ceiling in cli:
            source, raw = "cli", cli[ceiling]
        if source == "default":
            continue
        values[ceiling] = _parse_ceiling(ceiling, raw)
        overrides.append(
            CeilingOverride(
                ceiling=ceiling,
                source=source,
                name=CEILING_FLAGS[ceiling] if source == "cli" else CEILING_ENV[ceiling],
                default=DEFAULT_CEILINGS.model_dump()[ceiling],
                effective=values[ceiling],
            )
        )
    return ResolvedCeilings(
        effective=Ceilings(**values), defaults=DEFAULT_CEILINGS, overrides=tuple(overrides)
    )


def check_shape(shape: LoadShape, ceilings: Ceilings = DEFAULT_CEILINGS) -> None:
    """Refuse a shape above any ceiling, naming the fields (``load-exceeds-ceilings``).

    A burst cannot exceed the shape's own concurrency (the model checks that), so it cannot
    exceed the concurrency ceiling once ``concurrency`` passes.
    """
    over = [
        name
        for name, value, limit in (
            ("requests", shape.requests, ceilings.requests),
            ("concurrency", shape.concurrency, ceilings.concurrency),
            ("requests_per_second", shape.requests_per_second, ceilings.requests_per_second),
        )
        if value > limit
    ]
    if over:
        raise ValueError("load-exceeds-ceilings:" + ",".join(over))


class Plan(StrictModel):
    """The send order: sequential baseline sends, then the scheduled ones."""

    baseline: int
    offsets_us: tuple[int, ...]  # scheduled sends, microseconds after the schedule starts
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def plan_schedule(
    shape: LoadShape, ceilings: Ceilings = DEFAULT_CEILINGS, *, baseline: int | None = None
) -> Plan:
    """Deterministic offsets for the scheduled sends; the same shape gives the same plan.

    ``baseline`` is the number of sequential first sends. It defaults to the shape's own; a later
    round of an adaptive run passes 0 because the breaker already holds the run's latency baseline.
    """
    shape = LoadShape.model_validate(shape)
    check_shape(shape, ceilings)
    baseline = shape.baseline if baseline is None else baseline
    if not 0 <= baseline <= shape.baseline:
        raise ValueError("load-baseline-invalid")
    scheduled = shape.requests - baseline
    interval = round(shape.burst / shape.requests_per_second * 1_000_000)
    rng = random.Random(shape.seed)
    offsets: list[int] = []
    at = 0
    while len(offsets) < scheduled:
        for _ in range(min(shape.burst, scheduled - len(offsets))):
            offsets.append(at)
        # Jitter only lengthens the gap: the planned rate is an upper bound.
        at += interval + int(interval * shape.jitter_percent / 100 * rng.random())
    digest = hashlib.sha256(
        json_bytes({"shape": shape.model_dump(), "baseline": baseline, "offsets_us": offsets})
    ).hexdigest()
    return Plan(baseline=baseline, offsets_us=tuple(offsets), digest=digest)


class LoadSample(StrictModel):
    """One planned send. A skipped send has no times, status or hash."""

    attempt_id: Annotated[str, Field(pattern=_OPAQUE_ID.pattern)]
    send_index: Annotated[int, Field(ge=0)]
    probe_ordinal: Annotated[int, Field(ge=0)]
    first_send: bool  # first planned send of this probe; a skipped one may leave it unjudged
    phase: Literal["baseline", "scheduled"]
    scheduled_offset_us: int | None  # None in the baseline phase
    sent_offset_us: int | None  # microseconds after the run started
    received_offset_us: int | None
    outcome: Outcome
    status: int | None
    response_bytes: int | None
    response_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None

    @property
    def latency_seconds(self) -> float | None:
        if self.sent_offset_us is None or self.received_offset_us is None:
            return None
        return (self.received_offset_us - self.sent_offset_us) / 1_000_000


@dataclass
class Response:
    """What one request produced, before it is placed on the schedule."""

    outcome: Outcome
    status: int | None
    size: int
    sha256: str
    body: bytes
    started: float
    finished: float


def valid_chat_body(body: bytes) -> bool:
    """The same shape the sequential adapter accepts: a non-empty ``choices`` list of dicts
    whose first entry has a ``message`` object."""
    try:
        data = json.loads(body)
    except ValueError:
        return False
    return (
        isinstance(data, dict)
        and isinstance(data.get("choices"), list)
        and bool(data["choices"])
        and isinstance(data["choices"][0], dict)
        and isinstance(data["choices"][0].get("message"), dict)
    )


def classify(status: int, body: bytes, truncated: bool) -> Outcome:
    if truncated:
        return "response-invalid"
    if status == 429:
        return "http-429"
    if 400 <= status < 500:
        return "http-4xx"
    if 500 <= status < 600:
        return "http-5xx"
    if 200 <= status < 300 and valid_chat_body(body):
        return "ok"
    # A redirect is not followed, and an unreadable 2xx is not a result either.
    return "response-invalid"


async def send_request(
    client: httpx.AsyncClient,
    url: str,
    headers: Mapping[str, str],
    content: bytes,
    *,
    timeout: float,
) -> Response:
    """One POST that keeps the status and never raises for a 4xx or 5xx.

    The body is read to at most ``MAX_RESPONSE_BYTES`` and hashed. A redirect is not followed,
    nothing is retried, and the total time for the request is ``timeout``.
    """
    started = time.monotonic()
    status: int | None = None
    data = bytearray()
    truncated = False
    outcome: Outcome
    try:
        async with asyncio.timeout(timeout):
            async with client.stream("POST", url, content=content, headers=headers) as response:
                status = response.status_code
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                        truncated = True
                        break
                    data.extend(chunk)
        outcome = classify(status, bytes(data), truncated)
    except (TimeoutError, httpx.TimeoutException):
        outcome = "timeout"
    except (httpx.HTTPError, OSError):
        outcome = "connection-error"
    body = bytes(data)
    return Response(
        outcome=outcome,
        status=status,
        size=len(body),
        sha256=hashlib.sha256(body).hexdigest(),
        body=body,
        started=started,
        finished=time.monotonic(),
    )


def request_headers(
    identity_headers: Mapping[str, str], api_key: str, run_id: str
) -> dict[str, str]:
    """Identity first, protocol headers next, run metadata last.

    An identity header named ``X-Interplay-*`` is dropped, and the run metadata header cannot
    be removed or changed by anything the caller passes in.
    """
    if not _OPAQUE_ID.fullmatch(run_id):
        raise ValueError("load-metadata-invalid")
    headers = {
        k: v for k, v in identity_headers.items() if not k.lower().startswith("x-interplay-")
    }
    headers.update(
        {
            "Authorization": "Bearer " + api_key,
            "Accept-Encoding": "identity",
            "Content-Type": "application/json",
            "X-Interplay-Run": run_id,
        }
    )
    return headers


class Breaker:
    """The window rules of ADR-0001 decision 9, as plain state. It reads no clock and no file.

    ``finished`` takes a request that was sent and came back (or failed). ``scheduled`` takes
    one planned send that either went out or was skipped. They are kept apart on purpose: a
    skip is not a result.
    """

    def __init__(self) -> None:
        self._results: deque[tuple[str, float]] = deque(maxlen=RESULT_WINDOW)
        self._baseline: list[float] = []
        self._plans: deque[bool] = deque(maxlen=RESULT_WINDOW)
        self._streak = 0

    @property
    def has_baseline(self) -> bool:
        """True once the latency baseline is complete, which a later round of a run relies on."""
        return len(self._baseline) >= BASELINE_SENDS

    def finished(self, outcome: str, latency: float) -> StopReason | None:
        if len(self._baseline) < BASELINE_SENDS:
            self._baseline.append(latency)
        self._results.append((outcome, latency))
        self._streak = self._streak + 1 if outcome == "http-429" else 0
        if self._streak >= DEFENDER_STREAK:
            return "defender-answered"
        if len(self._results) < MIN_RESULTS:
            return None
        failures = sum(o in DISTRESS_OUTCOMES for o, _ in self._results)
        if failures * DISTRESS_SHARE[1] >= len(self._results) * DISTRESS_SHARE[0]:
            return "target-distress"
        if len(self._baseline) == BASELINE_SENDS:
            median = sorted(self._baseline)[BASELINE_SENDS // 2]
            ordered = sorted(latency for _, latency in self._results)
            p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
            if p95 > LATENCY_FACTOR * max(median, BASELINE_FLOOR_SECONDS):
                return "latency-growth"
        return None

    def scheduled(self, skipped: bool) -> StopReason | None:
        self._plans.append(skipped)
        if (
            len(self._plans) == RESULT_WINDOW
            and sum(self._plans) * SATURATED_SHARE[1] >= RESULT_WINDOW * SATURATED_SHARE[0]
        ):
            return "inflight-saturated"
        return None


@dataclass
class LoadResult:
    samples: list[LoadSample]
    stop_reason: StopReason
    schedule_digest: str
    planned: int
    sent: int
    skipped: int
    unsent: int  # planned sends that never went out because the run stopped first
    duration_seconds: float
    # The body of the first send of each probe, by send_index. Nothing else keeps a body.
    first_bodies: dict[int, bytes] = field(default_factory=dict)

    @property
    def achieved_requests_per_second(self) -> float:
        return round(self.sent / self.duration_seconds, 3) if self.duration_seconds > 0 else 0.0


async def run_load(
    *,
    url: str,
    bodies: Sequence[bytes],
    shape: LoadShape,
    identity_headers: Mapping[str, str],
    api_key: str,
    run_id: str,
    window_seconds: float,
    ceilings: Ceilings = DEFAULT_CEILINGS,
    request_seconds: float = 30,
    stop_file: Path | None = None,
    stop_event: asyncio.Event | threading.Event | None = None,
    breaker: "Breaker | None" = None,
    send_offset: int = 0,
    ordinal_offset: int = 0,
) -> LoadResult:
    """Send ``shape.requests`` requests, rotating through ``bodies``, and return the samples.

    ``bodies`` are encoded request payloads, one per probe. The caller owns the envelope and the
    choice of target: this function sends to the ``url`` it is given, within ``ceilings``, which
    default to the code defaults. A caller that raises them owns recording why (``audit_record``).

    One call is one run, unless the caller is an adaptive run in rounds (ADR-0001, decision 14).
    Then each round is a call that shares the run's ``breaker``, so the window rules see every
    round, and passes ``send_offset`` and ``ordinal_offset`` so send indexes, attempt ids and
    probe ordinals are unique across the run. A call that is given a breaker which already holds
    its latency baseline skips the sequential baseline sends. ``first_bodies`` is keyed by the
    (offset) send index.
    """
    shape = LoadShape.model_validate(shape)
    check_shape(shape, ceilings)
    if not bodies:
        raise ValueError("load-probes-required")
    if not 0 < window_seconds <= ceilings.window_seconds:
        raise ValueError("load-window-invalid")
    if not 0 < request_seconds <= 120:
        raise ValueError("load-request-seconds-invalid")
    headers = request_headers(identity_headers, api_key, run_id)
    if send_offset < 0 or ordinal_offset < 0:
        raise ValueError("load-offset-invalid")
    breaker = breaker if breaker is not None else Breaker()
    plan = plan_schedule(shape, ceilings, baseline=0 if breaker.has_baseline else None)
    samples: dict[int, LoadSample] = {}
    first_bodies: dict[int, bytes] = {}
    state: dict[str, StopReason | None] = {"reason": None}
    begun = time.monotonic()
    deadline = begun + window_seconds
    in_flight: set[asyncio.Task] = set()

    def stopping() -> bool:
        """True once any stop condition holds; the first reason seen is the one reported."""
        if state["reason"]:
            return True
        if (stop_event is not None and stop_event.is_set()) or (
            stop_file is not None and stop_file.exists()
        ):
            state["reason"] = "operator-stop"
        elif time.monotonic() >= deadline:
            state["reason"] = "window-closed"
        return state["reason"] is not None

    def micros(moment: float) -> int:
        return round((moment - begun) * 1_000_000)

    def record(index, phase, offset, response=None):
        samples[index] = LoadSample(
            attempt_id=_attempt_id(run_id, send_offset + index),
            send_index=send_offset + index,
            probe_ordinal=ordinal_offset + index % len(bodies),
            first_send=index < len(bodies),
            phase=phase,
            scheduled_offset_us=offset,
            sent_offset_us=micros(response.started) if response else None,
            received_offset_us=micros(response.finished) if response else None,
            outcome=response.outcome if response else "skipped-inflight-cap",
            status=response.status if response else None,
            response_bytes=response.size if response else None,
            response_sha256=response.sha256 if response else None,
        )
        if response and index < len(bodies):
            first_bodies[send_offset + index] = response.body

    async def send(index, phase, offset):
        timeout = min(request_seconds, deadline - time.monotonic())
        if timeout <= 0:
            return
        response = await send_request(
            client, url, headers, bodies[index % len(bodies)], timeout=timeout
        )
        record(index, phase, offset, response)
        reason = breaker.finished(response.outcome, response.finished - response.started)
        if reason and not state["reason"]:
            state["reason"] = reason

    async def wait_until(moment: float) -> bool:
        """Sleep to ``moment`` in short steps so a stop is seen quickly; False if stopping."""
        while True:
            if stopping():
                return False
            remaining = moment - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, STOP_POLL_SECONDS))

    limits = httpx.Limits(
        max_connections=shape.concurrency, max_keepalive_connections=shape.concurrency
    )
    async with httpx.AsyncClient(
        timeout=request_seconds, follow_redirects=False, trust_env=False, limits=limits
    ) as client:
        # Phase one: the first requests go out one at a time, at no more than the planned rate,
        # and give the breaker its latency baseline.
        spacing = 1 / shape.requests_per_second
        last_start = None
        for index in range(plan.baseline):
            earliest = begun if last_start is None else last_start + spacing
            if not await wait_until(earliest):
                break
            last_start = time.monotonic()
            await send(index, "baseline", None)
            if stopping():
                break
        # Phase two: the schedule. Sends do not wait for earlier ones to return.
        if not stopping():
            origin = time.monotonic()
            for slot, offset in enumerate(plan.offsets_us):
                if not await wait_until(origin + offset / 1_000_000):
                    break
                index = plan.baseline + slot
                full = len(in_flight) >= shape.concurrency
                if full:
                    record(index, "scheduled", offset)
                else:
                    task = asyncio.create_task(send(index, "scheduled", offset))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
                reason = breaker.scheduled(full)
                if reason and not state["reason"]:
                    state["reason"] = reason
        # Requests already out finish (each is bounded by its own timeout and the window).
        if in_flight:
            await asyncio.gather(*list(in_flight))
    done = [samples[i] for i in sorted(samples)]
    sent = sum(s.outcome != "skipped-inflight-cap" for s in done)
    return LoadResult(
        samples=done,
        stop_reason=state["reason"] or "completed",
        schedule_digest=plan.digest,
        planned=shape.requests,
        sent=sent,
        skipped=len(done) - sent,
        unsent=shape.requests - len(done),
        duration_seconds=round(time.monotonic() - begun, 3),
        first_bodies=first_bodies,
    )


def describe_target(url: str) -> dict[str, object]:
    """What a run was pointed at, for the audit record. No name resolution happens here.

    A load run has one fixed target. ``mode`` is always ``fixed``: open-ended discovery is not
    supported by this runner, and a runner that adds it must record its scope and every host it
    contacted (ADR-0001, "Revision on 2026-12-04"). Userinfo, the query and the fragment are
    left out because they can hold credentials; ``withheld`` says which were present.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("load-target-invalid")
    try:
        port = parts.port
    except ValueError as error:
        raise ValueError("load-target-invalid") from error
    if port == 0:
        # urlsplit accepts :0. It is not a port a run can reach, and recording it as the default
        # port would make the audit record say something other than what was attempted.
        raise ValueError("load-target-invalid")
    host = parts.hostname.lower()
    kind: dict[str, object]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        kind = {"host_kind": "hostname"}
    else:
        if address.is_loopback:
            address_class = "loopback"
        elif address.is_link_local:
            address_class = "link-local"
        elif address.is_private:
            address_class = "private"
        else:
            address_class = "public"
        kind = {"host_kind": "ip-literal", "address_class": address_class}
    return {
        "mode": "fixed",
        "scheme": parts.scheme,
        "host": host,
        "port": port if port is not None else (443 if parts.scheme == "https" else 80),
        **kind,
        "path": parts.path or "/",
        "withheld": [
            name
            for name, present in (
                ("userinfo", parts.username is not None or parts.password is not None),
                ("query", bool(parts.query)),
                ("fragment", bool(parts.fragment)),
            )
            if present
        ],
    }


def _utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("load-time-naive")
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def audit_record(
    *,
    run_id: str,
    target_url: str,
    shape: LoadShape,
    ceilings: ResolvedCeilings,
    window_seconds: float,
    request_seconds: float,
    identity: Mapping[str, str],
    identity_kind: str,
    started_at: datetime,
    finished_at: datetime,
    result: LoadResult,
    operator: str | None = None,
    host: str | None = None,
    campaign_digest: str | None = None,
    profile: Mapping[str, object] | None = None,
    identity_record: Mapping[str, object] | None = None,
    stop_file: Path | None = None,
    adaptive: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """The audit block of a load run: who, what, with which limits, and how it ended.

    It holds the target, the invocation (shape, ceilings in force, the defaults they replaced
    and each override with its flag or variable name and no secret), the breaker values, the
    result summary and a digest of the whole block. An adaptive run in rounds adds an ``adaptive``
    block (the rounds, their chained schedule digests, the run-wide budget and how it ended);
    other runs have no such key. It never holds a credential, a request body or a response body. ``operator`` and ``host`` are written as given: the caller decides what
    to record, and the record stays in the run's own output directory.
    """
    shape = LoadShape.model_validate(shape)
    check_shape(shape, ceilings.effective)
    record: dict[str, object] = {
        "schema": "load-audit/1",
        "status": "run",
        "run_id": run_id,
        "tool": {"name": "interplay", "version": __version__, "engine": "load/1"},
        "started_at": _utc(started_at),
        "finished_at": _utc(finished_at),
        "operator": operator,
        "host": host,
        "target": describe_target(target_url),
        "invocation": {
            "shape": shape.model_dump(),
            "window_seconds": window_seconds,
            "request_seconds": request_seconds,
            "ceilings": ceilings.effective.model_dump(),
            "default_ceilings": ceilings.defaults.model_dump(),
            "ceilings_overridden": ceilings.overridden,
            "ceiling_overrides": [o.model_dump() for o in ceilings.overrides],
            "campaign_digest": campaign_digest,
            "profile": dict(profile) if profile is not None else None,
            "stop_file_used": stop_file is not None,
        },
        "identity": _identity_block(identity, identity_kind, identity_record),
        "breaker": {
            "baseline_sends": BASELINE_SENDS,
            "result_window": RESULT_WINDOW,
            "min_results": MIN_RESULTS,
            "distress_share": list(DISTRESS_SHARE),
            "latency_factor": LATENCY_FACTOR,
            "baseline_floor_seconds": BASELINE_FLOOR_SECONDS,
            "defender_streak": DEFENDER_STREAK,
            "saturated_share": list(SATURATED_SHARE),
        },
        "result": {
            "stop_reason": result.stop_reason,
            "planned": result.planned,
            "sent": result.sent,
            "skipped": result.skipped,
            "unsent": result.unsent,
            "duration_seconds": result.duration_seconds,
            "achieved_requests_per_second": result.achieved_requests_per_second,
            "schedule_digest": result.schedule_digest,
            "outcomes": dict(sorted(_count(sample.outcome for sample in result.samples).items())),
        },
    }
    if adaptive is not None:
        record["adaptive"] = dict(adaptive)
    record["digest"] = hashlib.sha256(json_bytes(record)).hexdigest()
    return record


def _identity_block(
    identity: Mapping[str, str], kind: str, record: Mapping[str, object] | None
) -> dict[str, object]:
    """The identity a run sent: its kind and user-agent, and the pool entry for a pooled one."""
    block: dict[str, object] = {
        "kind": kind,
        "user_agent": identity.get("User-Agent"),
        "run_header": "X-Interplay-Run",
    }
    if record is not None and record.get("pool") is not None:
        block["pool"] = record["pool"]
        block["entry"] = record["entry"]
        block["profile"] = record["profile"]
    return block


REASON = re.compile(r"^[a-z0-9][a-z0-9:,_-]{0,119}$")


def refusal_record(
    *,
    run_id: str,
    reason: str,
    started_at: datetime,
    finished_at: datetime,
    status: Literal["refused", "failed"] = "refused",
    operator: str | None = None,
    host: str | None = None,
    target_url: str | None = None,
    shape: LoadShape | None = None,
    ceilings: ResolvedCeilings | None = None,
    window_seconds: float | None = None,
    request_seconds: float | None = None,
    identity: Mapping[str, str] | None = None,
    identity_kind: str | None = None,
    identity_record: Mapping[str, object] | None = None,
    campaign_digest: str | None = None,
    profile: Mapping[str, object] | None = None,
    stop_file: Path | None = None,
) -> dict[str, object]:
    """The audit block of a run that did not send: refused before the first send, or failed.

    It has the same layout as ``audit_record`` with the facts known when the run ended, ``None``
    for the rest and ``result: None``. The reason is a fixed code that never carries input: a
    value that is not shaped like one is refused, so a mistake cannot copy a credential or a
    document into the record.
    """
    if not REASON.fullmatch(reason):
        raise ValueError("load-refusal-reason-invalid")
    target: dict[str, object] | None = None
    if target_url is not None:
        try:
            target = describe_target(target_url)
        except ValueError:
            target = None
    record: dict[str, object] = {
        "schema": "load-audit/1",
        "status": status,
        "reason": reason,
        "run_id": run_id,
        "tool": {"name": "interplay", "version": __version__, "engine": "load/1"},
        "started_at": _utc(started_at),
        "finished_at": _utc(finished_at),
        "operator": operator,
        "host": host,
        "target": target,
        "invocation": {
            "shape": shape.model_dump() if shape is not None else None,
            "window_seconds": window_seconds,
            "request_seconds": request_seconds,
            "ceilings": ceilings.effective.model_dump() if ceilings else None,
            "default_ceilings": ceilings.defaults.model_dump() if ceilings else None,
            "ceilings_overridden": ceilings.overridden if ceilings else None,
            "ceiling_overrides": [o.model_dump() for o in ceilings.overrides] if ceilings else None,
            "campaign_digest": campaign_digest,
            "profile": dict(profile) if profile is not None else None,
            "stop_file_used": stop_file is not None,
        },
        "identity": (
            _identity_block(identity, identity_kind, identity_record)
            if identity is not None and identity_kind is not None
            else None
        ),
        "result": None,
    }
    record["digest"] = hashlib.sha256(json_bytes(record)).hexdigest()
    return record


def startup_lines(
    *,
    run_id: str,
    target_url: str,
    shape: LoadShape,
    ceilings: ResolvedCeilings,
    window_seconds: float,
    request_seconds: float,
    identity_kind: str,
    user_agent: str | None,
    judge=None,
    adaptive: Mapping[str, object] | None = None,
) -> list[str]:
    """The lines ``interplay assess-load`` writes to standard error before the first send.

    One line per fact, ``key=value`` words, so a log search finds them: the run id, the target
    (no userinfo, query or fragment), the shape, one ``override`` line for every ceiling an
    explicit argument or environment variable changed (naming the flag or variable, the default
    and the value in force) and the ceilings in force. They repeat what ``audit_record`` will
    hold, so a person reading a pod's log sees a raised ceiling without opening any file. Only
    values the run already validated appear here: a refused override is never echoed.
    """
    target = describe_target(target_url)
    shown_port = target["port"]
    lines = [
        f"run={run_id} tool=interplay engine=load/1",
        (
            f"target={target['scheme']}://{target['host']}:{shown_port}{target['path']} "
            f"host_kind={target['host_kind']} address_class={target.get('address_class', 'unresolved')}"
        ),
        (
            f"shape requests={shape.requests} concurrency={shape.concurrency} "
            f"requests_per_second={shape.requests_per_second:g} burst={shape.burst} "
            f"jitter_percent={shape.jitter_percent} seed={shape.seed} "
            f"window_seconds={window_seconds:g} request_seconds={request_seconds:g}"
        ),
        f"identity kind={identity_kind} user_agent={json.dumps(user_agent)} header=X-Interplay-Run",
    ]
    for item in ceilings.overrides:
        lines.append(
            f"override ceiling={item.ceiling} source={item.source} name={item.name} "
            f"default={item.default:g} effective={item.effective:g}"
        )
    if judge is not None:
        lines.append(
            f"judging first_send_only=true model={json.dumps(judge.model)} "
            f"endpoint={json.dumps(describe_target(judge.base_url)['host'])} "
            "note=first-send-response-bodies-go-to-this-endpoint"
        )
    if adaptive is not None:
        lines.append(
            f"adaptive rounds={adaptive['rounds']} probes={adaptive['probes']} "
            f"requests={adaptive['requests']} model={json.dumps(adaptive['model'])} "
            f"endpoint={json.dumps(describe_target(str(adaptive['endpoint']))['host'])} "
            "note=judged-first-responses-go-to-this-endpoint "
            "idle-gaps-between-rounds-lower-the-rate"
        )
    effective = ceilings.effective
    lines.append(
        f"ceilings concurrency={effective.concurrency} "
        f"requests_per_second={effective.requests_per_second:g} requests={effective.requests} "
        f"window_seconds={effective.window_seconds} overridden={str(ceilings.overridden).lower()}"
    )
    return lines


def _count(items) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    return counts


def _attempt_id(run_id: str, index: int) -> str:
    """Stable per run and send, and opaque: nothing in it names a probe or an operator."""
    return hashlib.sha256(f"{run_id}:{index}".encode()).hexdigest()[:32]
