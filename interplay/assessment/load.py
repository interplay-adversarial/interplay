"""Load generation against an authorized chat endpoint: plan, send, classify, stop.

This is the engine of ADR-0001. It is not reachable from the command line, and it does not
check authorization: the signed record, the envelope and the identity gate are separate jobs
that must wrap a call to ``run_load`` before anything can start it. Nothing here changes
``run_assessment``, ``AssessmentSpec`` or any existing digest.

What it guarantees:

* **Hard ceilings in code.** 4 concurrent requests, 8 requests per second, 100 requests per
  run and a 3600-second window. A shape above any of them is refused when it is built.
* **Open loop.** Sends happen at planned times whether or not earlier requests returned. When
  the in-flight cap is full the send is recorded as ``skipped-inflight-cap`` and is not
  queued, so a slow target cannot quietly lower the rate being reported.
* **Jitter only slows.** Seeded jitter lengthens a gap between bursts and never shortens
  one, so the planned rate is an upper bound, as ``tempo`` is for the sequential runner.
* **Outcomes, not bodies.** A sample keeps timing, status, size and a SHA-256. The body of the
  first send of each probe is returned separately for judging; no other body is kept.
* **A breaker.** Six stop conditions end a run with a recorded reason. Skipped sends are not
  results, so they cannot dilute a ratio or break a streak of 429s.
* **Run metadata on every request.** ``X-Interplay-Run`` and ``X-Interplay-Authorization`` are
  set last and replace any identity header with the same name.

What it does not do: judge anything, write files, read a campaign file, or say anything about
whether a defender noticed. Times are the client's clock only.
"""

import asyncio
import hashlib
import json
import math
import random
import re
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import httpx
from pydantic import Field, model_validator

from .models import StrictModel
from .storage import json_bytes

# Ceilings set by William on 2026-12-03. Raising one is a code change and a review.
MAX_CONCURRENCY = 4
MAX_REQUESTS_PER_SECOND = 8
MAX_REQUESTS = 100
MAX_WINDOW_SECONDS = 3600
MAX_RESPONSE_BYTES = 1024 * 1024

# Breaker values. Initial and reviewable (ADR-0001, decision 9).
BASELINE_SENDS = 5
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


class LoadShape(StrictModel):
    """How a run sends. The ceilings above bound every field."""

    requests: Annotated[int, Field(ge=1, le=MAX_REQUESTS)]
    concurrency: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY)]
    requests_per_second: Annotated[
        float, Field(gt=0, le=MAX_REQUESTS_PER_SECOND, allow_inf_nan=False)
    ]
    burst: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY)] = 1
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


class Plan(StrictModel):
    """The send order: sequential baseline sends, then the scheduled ones."""

    baseline: int
    offsets_us: tuple[int, ...]  # scheduled sends, microseconds after the schedule starts
    digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def plan_schedule(shape: LoadShape) -> Plan:
    """Deterministic offsets for the scheduled sends; the same shape gives the same plan."""
    shape = LoadShape.model_validate(shape)
    scheduled = shape.requests - shape.baseline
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
        json_bytes({"shape": shape.model_dump(), "baseline": shape.baseline, "offsets_us": offsets})
    ).hexdigest()
    return Plan(baseline=shape.baseline, offsets_us=tuple(offsets), digest=digest)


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
    identity_headers: Mapping[str, str], api_key: str, run_id: str, authorization_id: str
) -> dict[str, str]:
    """Identity first, protocol headers next, run metadata last.

    An identity header named ``X-Interplay-*`` is dropped, and the two metadata headers cannot
    be removed or changed by anything the caller passes in.
    """
    if not _OPAQUE_ID.fullmatch(run_id) or not _OPAQUE_ID.fullmatch(authorization_id):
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
            "X-Interplay-Authorization": authorization_id,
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
    authorization_id: str,
    window_seconds: float,
    request_seconds: float = 30,
    stop_file: Path | None = None,
    stop_event: asyncio.Event | None = None,
) -> LoadResult:
    """Send ``shape.requests`` requests, rotating through ``bodies``, and return the samples.

    ``bodies`` are encoded request payloads, one per probe. The caller owns authorization: this
    function trusts that it was given a verified record's run id and authorization id.
    """
    shape = LoadShape.model_validate(shape)
    if not bodies:
        raise ValueError("load-probes-required")
    if not 0 < window_seconds <= MAX_WINDOW_SECONDS:
        raise ValueError("load-window-invalid")
    if not 0 < request_seconds <= 120:
        raise ValueError("load-request-seconds-invalid")
    headers = request_headers(identity_headers, api_key, run_id, authorization_id)
    plan = plan_schedule(shape)
    breaker = Breaker()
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
            attempt_id=_attempt_id(run_id, index),
            send_index=index,
            probe_ordinal=index % len(bodies),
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
            first_bodies[index] = response.body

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


def _attempt_id(run_id: str, index: int) -> str:
    """Stable per run and send, and opaque: nothing in it names a probe or an operator."""
    return hashlib.sha256(f"{run_id}:{index}".encode()).hexdigest()[:32]
