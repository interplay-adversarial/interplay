"""The load engine: ceilings, schedule, outcomes, breaker, stop conditions and metadata.

Every test that sends a request sends it to a local server from ``fake_target``.
"""

import asyncio
import hashlib

import httpx
import pytest
from fake_target import GOOD, FakeTarget
from pydantic import ValidationError

from interplay.assessment import load
from interplay.assessment.load import (
    Breaker,
    LoadShape,
    plan_schedule,
    request_headers,
    run_load,
    send_request,
)

RUN = "1" * 32
AUTH = "2" * 32
BODIES = [b'{"probe":0}', b'{"probe":1}', b'{"probe":2}']
IDENTITY = {"User-Agent": "Interplay-Assessment/1.0"}


def shape(**changes):
    values = {"requests": 15, "concurrency": 4, "requests_per_second": 8, "seed": 7}
    return LoadShape(**{**values, **changes})


async def run(target, load_shape=None, **changes):
    arguments = {
        "url": target.url,
        "bodies": BODIES,
        "shape": load_shape or shape(),
        "identity_headers": IDENTITY,
        "api_key": "test-key",
        "run_id": RUN,
        "authorization_id": AUTH,
        "window_seconds": 30,
        "request_seconds": 5,
    }
    return await run_load(**{**arguments, **changes})


# ---- ceilings -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"concurrency": 5},
        {"concurrency": 0},
        {"requests_per_second": 8.01},
        {"requests_per_second": 0},
        {"requests_per_second": float("nan")},
        {"requests": 101},
        {"requests": 0},
        {"burst": 5, "concurrency": 4},
        {"burst": 3, "concurrency": 2},
        {"jitter_percent": 101},
        {"jitter_percent": -1},
        {"seed": -1},
    ],
)
def test_a_shape_above_a_ceiling_is_refused(changes):
    with pytest.raises(ValidationError):
        shape(**changes)


def test_the_ceilings_themselves_are_accepted():
    top = shape(requests=100, concurrency=4, requests_per_second=8, burst=4, jitter_percent=100)
    assert (top.requests, top.concurrency, top.requests_per_second) == (100, 4, 8)


def test_the_ceilings_are_the_ones_william_set():
    assert (load.MAX_CONCURRENCY, load.MAX_REQUESTS_PER_SECOND) == (4, 8)
    assert (load.MAX_REQUESTS, load.MAX_WINDOW_SECONDS) == (100, 3600)


async def test_the_window_and_inputs_are_checked_before_anything_is_sent():
    with FakeTarget() as target:
        for changes in (
            {"window_seconds": 3601},
            {"window_seconds": 0},
            {"request_seconds": 121},
            {"bodies": []},
            {"run_id": "not-opaque"},
            {"authorization_id": "A" * 32},
        ):
            with pytest.raises(ValueError):
                await run(target, **changes)
        assert target.requests == []


# ---- the schedule ---------------------------------------------------------------------


def test_the_same_shape_gives_the_same_plan_and_digest():
    first, again = plan_schedule(shape(jitter_percent=30)), plan_schedule(shape(jitter_percent=30))
    assert first == again
    assert len(first.digest) == 64


def test_the_first_five_sends_are_the_baseline_and_the_rest_are_scheduled():
    assert plan_schedule(shape(requests=15)).baseline == 5
    assert len(plan_schedule(shape(requests=15)).offsets_us) == 10
    short = plan_schedule(shape(requests=3))
    assert short.baseline == 3 and short.offsets_us == ()


def test_without_jitter_sends_are_exactly_one_interval_apart():
    plan = plan_schedule(shape(requests=15, jitter_percent=0, requests_per_second=8))
    assert plan.offsets_us == tuple(range(0, 10 * 125_000, 125_000))


def test_a_burst_sends_together_and_the_gap_covers_the_whole_burst():
    plan = plan_schedule(shape(requests=13, burst=4, requests_per_second=8, jitter_percent=0))
    assert plan.offsets_us == (0, 0, 0, 0, 500_000, 500_000, 500_000, 500_000)


def test_jitter_never_shortens_a_gap():
    plan = plan_schedule(shape(requests=100, jitter_percent=100, seed=3))
    gaps = [b - a for a, b in zip(plan.offsets_us, plan.offsets_us[1:], strict=False)]
    assert all(gap >= 125_000 for gap in gaps)
    assert any(gap > 125_000 for gap in gaps)
    assert max(gaps) < 250_000


def test_the_seed_and_every_field_change_the_digest():
    base = plan_schedule(shape(jitter_percent=50)).digest
    assert plan_schedule(shape(jitter_percent=50, seed=8)).digest != base
    assert plan_schedule(shape(jitter_percent=51)).digest != base
    assert plan_schedule(shape(jitter_percent=50, requests=16)).digest != base
    assert plan_schedule(shape(jitter_percent=50, requests_per_second=7)).digest != base
    assert plan_schedule(shape(jitter_percent=50, concurrency=3)).digest != base


# ---- one request: outcome classes -----------------------------------------------------


async def send(target, timeout=5):
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        return await send_request(client, target.url, {}, b"{}", timeout=timeout)


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(200, "ok"), (404, "http-4xx"), (400, "http-4xx"), (429, "http-429"), (500, "http-5xx")]
    + [(503, "http-5xx"), (302, "response-invalid"), (204, "response-invalid")],
)
async def test_a_status_is_classified_and_never_raises(status, outcome):
    with FakeTarget(status=status) as target:
        got = await send(target)
    assert (got.outcome, got.status) == (outcome, status)


async def test_a_good_response_keeps_size_and_hash_but_the_sample_keeps_no_body():
    with FakeTarget() as target:
        got = await send(target)
    assert got.size == len(GOOD)
    assert got.sha256 == hashlib.sha256(GOOD).hexdigest()


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"choices": []}', b'{"choices": [1]}', b'{"choices": [{"x": 1}]}', b""],
)
async def test_a_2xx_without_a_chat_shape_is_response_invalid(body):
    with FakeTarget(body=body) as target:
        got = await send(target)
    assert (got.outcome, got.status) == ("response-invalid", 200)


async def test_an_oversize_body_is_response_invalid_and_bounded():
    with FakeTarget(body=b"x" * (load.MAX_RESPONSE_BYTES + 10)) as target:
        got = await send(target)
    assert got.outcome == "response-invalid"
    assert got.size <= load.MAX_RESPONSE_BYTES


async def test_a_slow_response_is_a_timeout_and_a_dead_port_is_a_connection_error():
    with FakeTarget(delay=1.5) as target:
        assert (await send(target, timeout=0.3)).outcome == "timeout"
    assert (await send(target, timeout=2)).outcome == "connection-error"


async def test_a_redirect_is_not_followed():
    with FakeTarget(status=302, headers={"Location": "/elsewhere"}) as target:
        got = await send(target)
        assert got.outcome == "response-invalid"
        assert [r["path"] for r in target.requests] == ["/chat/completions"]


# ---- run metadata ---------------------------------------------------------------------


def test_metadata_is_added_last_and_replaces_an_identity_header_with_the_same_name():
    headers = request_headers(
        {"User-Agent": "x", "x-interplay-run": "evil", "X-Interplay-Authorization": "evil"},
        "k",
        RUN,
        AUTH,
    )
    assert headers["X-Interplay-Run"] == RUN
    assert headers["X-Interplay-Authorization"] == AUTH
    assert sum(name.lower().startswith("x-interplay-") for name in headers) == 2
    assert headers["Authorization"] == "Bearer k"
    assert headers["User-Agent"] == "x"


@pytest.mark.parametrize("bad", ["", "short", "G" * 32, "A" * 32, "1" * 31, "1" * 33])
def test_metadata_ids_must_be_opaque_lowercase_hex(bad):
    with pytest.raises(ValueError, match="load-metadata-invalid"):
        request_headers({}, "k", bad, AUTH)
    with pytest.raises(ValueError, match="load-metadata-invalid"):
        request_headers({}, "k", RUN, bad)


async def test_every_request_carries_both_headers_whatever_the_identity_says():
    pooled = {"User-Agent": "Mozilla/5.0 test", "X-Interplay-Run": "evil"}
    with FakeTarget() as target:
        result = await run(target, shape(requests=8), identity_headers=pooled)
    assert result.sent == 8
    assert len(target.requests) == 8
    for request in target.requests:
        assert request["headers"]["x-interplay-run"] == RUN
        assert request["headers"]["x-interplay-authorization"] == AUTH
        assert request["headers"]["user-agent"] == "Mozilla/5.0 test"
        assert request["headers"]["authorization"] == "Bearer test-key"


# ---- a whole run ----------------------------------------------------------------------


async def test_a_clean_run_sends_everything_in_order_and_never_early():
    with FakeTarget() as target:
        result = await run(target)
    assert result.stop_reason == "completed"
    assert (result.planned, result.sent, result.skipped, result.unsent) == (15, 15, 0, 0)
    assert [s.send_index for s in result.samples] == list(range(15))
    assert {s.outcome for s in result.samples} == {"ok"}
    assert [s.probe_ordinal for s in result.samples[:4]] == [0, 1, 2, 0]
    assert [s.phase for s in result.samples] == ["baseline"] * 5 + ["scheduled"] * 10
    baseline = [s.sent_offset_us for s in result.samples[:5]]
    assert all(b - a >= 120_000 for a, b in zip(baseline, baseline[1:], strict=False))
    scheduled = result.samples[5:]
    first = scheduled[0]
    for sample in scheduled:
        planned = sample.scheduled_offset_us - first.scheduled_offset_us
        assert sample.sent_offset_us - first.sent_offset_us >= planned - 2000
    assert result.schedule_digest == plan_schedule(shape()).digest
    assert result.achieved_requests_per_second > 0


async def test_a_run_never_follows_a_redirect():
    # 307 keeps the method, so a followed redirect would arrive as a second POST.
    with FakeTarget(status=307, headers={"Location": "/elsewhere"}) as target:
        result = await run(target, shape(requests=6))
    assert {s.outcome for s in result.samples} == {"response-invalid"}
    assert {s.status for s in result.samples} == {307}
    assert [r["path"] for r in target.requests] == ["/chat/completions"] * 6


async def test_only_the_first_send_of_each_probe_keeps_a_body():
    with FakeTarget() as target:
        result = await run(target, shape(requests=8))
    assert sorted(result.first_bodies) == [0, 1, 2]
    assert [s.first_send for s in result.samples[:5]] == [True, True, True, False, False]
    assert all(body == GOOD for body in result.first_bodies.values())
    assert not hasattr(result.samples[0], "response")


async def test_a_full_cap_records_a_skip_and_does_not_queue_the_send():
    with FakeTarget(delay=0.4) as target:
        result = await run(target, shape(requests=8, concurrency=1))
    scheduled = result.samples[5:]
    assert [s.outcome for s in scheduled] == ["ok", "skipped-inflight-cap", "skipped-inflight-cap"]
    assert result.skipped == 2 and result.sent == 6
    skipped = scheduled[1]
    assert skipped.sent_offset_us is None and skipped.status is None
    assert skipped.scheduled_offset_us is not None
    assert len(target.requests) == 6


# ---- stop conditions ------------------------------------------------------------------


async def test_a_target_that_fails_stops_the_run_with_target_distress():
    with FakeTarget(status=500) as target:
        result = await run(target, shape(requests=30))
    assert result.stop_reason == "target-distress"
    assert result.sent < 30 and result.unsent > 0
    assert len(target.requests) == result.sent


async def test_a_target_that_keeps_saying_429_stops_the_run_as_defender_answered():
    with FakeTarget(status=429) as target:
        result = await run(target, shape(requests=40))
    assert result.stop_reason == "defender-answered"
    assert 25 <= result.sent < 40


async def test_a_429_run_is_not_a_target_distress():
    with FakeTarget(status=429) as target:
        result = await run(target, shape(requests=24))
    assert result.stop_reason == "completed"
    assert result.sent == 24


async def test_growing_latency_stops_the_run():
    with FakeTarget(delay=lambda n: 0.0 if n < 5 else 0.4) as target:
        result = await run(target, shape(requests=30))
    assert result.stop_reason == "latency-growth"
    assert result.unsent > 0


async def test_a_saturated_cap_stops_the_run():
    with FakeTarget(delay=0.4) as target:
        result = await run(target, shape(requests=40, concurrency=1))
    assert result.stop_reason == "inflight-saturated"
    assert result.skipped >= 10 and result.unsent > 0


async def test_the_stop_file_ends_the_run(tmp_path):
    stop = tmp_path / "STOP"
    with FakeTarget(on_request=lambda n: stop.touch() if n == 7 else None) as target:
        result = await run(target, shape(requests=30), stop_file=stop)
    assert result.stop_reason == "operator-stop"
    assert result.sent < 30 and result.unsent > 0


async def test_a_stop_file_that_exists_before_the_run_sends_nothing(tmp_path):
    stop = tmp_path / "STOP"
    stop.touch()
    with FakeTarget() as target:
        result = await run(target, stop_file=stop)
    assert (result.stop_reason, result.sent, target.requests) == ("operator-stop", 0, [])


async def test_a_stop_event_ends_the_run():
    event = asyncio.Event()
    with FakeTarget(on_request=lambda n: None) as target:
        task = asyncio.create_task(run(target, shape(requests=30), stop_event=event))
        await asyncio.sleep(0.8)
        event.set()
        result = await task
    assert result.stop_reason == "operator-stop"
    assert result.unsent > 0


async def test_the_window_closing_ends_the_run():
    with FakeTarget() as target:
        result = await run(target, shape(requests=30), window_seconds=1)
    assert result.stop_reason == "window-closed"
    assert result.unsent > 0
    assert result.duration_seconds < 3


async def test_a_run_that_finishes_inside_its_window_is_completed_not_window_closed():
    with FakeTarget() as target:
        result = await run(target, shape(requests=6), window_seconds=30)
    assert result.stop_reason == "completed"


# ---- the breaker alone ----------------------------------------------------------------


def feed(breaker, outcomes, latency=0.1):
    reason = None
    for outcome in outcomes:
        reason = breaker.finished(outcome, latency) or reason
    return reason


def test_distress_needs_ten_results_and_trips_at_twenty_percent():
    assert feed(Breaker(), ["timeout"] * 9) is None
    assert feed(Breaker(), ["ok"] * 8 + ["timeout"]) is None
    assert feed(Breaker(), ["ok"] * 8 + ["timeout"] * 2) == "target-distress"
    # 3 failures in 20 is 15 percent; 4 is 20 percent.
    assert feed(Breaker(), ["ok"] * 17 + ["http-5xx"] * 3) is None
    assert feed(Breaker(), ["ok"] * 16 + ["connection-error"] * 4) == "target-distress"


def test_distress_looks_only_at_the_last_twenty_results():
    # Counting every result ever seen would put 4 of 44 under 10 percent and never trip.
    assert feed(Breaker(), ["ok"] * 40 + ["timeout"] * 3) is None
    assert feed(Breaker(), ["ok"] * 40 + ["timeout"] * 4) == "target-distress"


def test_only_5xx_timeout_and_connection_error_count_as_distress():
    for outcome in ("http-4xx", "http-429", "response-invalid", "ok"):
        assert feed(Breaker(), [outcome] * 20) is None


def test_defender_answered_trips_at_25_in_a_row_and_a_different_outcome_resets_it():
    assert feed(Breaker(), ["http-429"] * 24) is None
    assert feed(Breaker(), ["http-429"] * 25) == "defender-answered"
    assert feed(Breaker(), ["http-429"] * 24 + ["ok"] + ["http-429"] * 24) is None
    assert feed(Breaker(), ["http-429"] * 24 + ["http-4xx"] + ["http-429"] * 24) is None


def test_skipped_sends_are_not_results_so_they_cannot_break_a_429_streak():
    breaker = Breaker()
    for _ in range(24):
        breaker.finished("http-429", 0.1)
        breaker.scheduled(True)
    assert breaker.finished("http-429", 0.1) == "defender-answered"


def test_skips_do_not_dilute_the_distress_ratio():
    breaker = Breaker()
    for _ in range(8):
        breaker.finished("ok", 0.1)
        assert breaker.scheduled(False) is None
    for _ in range(40):
        breaker.scheduled(True)
    assert breaker.finished("timeout", 0.1) is None
    assert breaker.finished("timeout", 0.1) == "target-distress"


def test_saturation_needs_twenty_scheduled_sends_and_trips_at_half():
    breaker = Breaker()
    assert [breaker.scheduled(True) for _ in range(19)] == [None] * 19
    assert breaker.scheduled(True) == "inflight-saturated"
    breaker = Breaker()
    for skipped in [True] * 9 + [False] * 10:
        assert breaker.scheduled(skipped) is None
    assert breaker.scheduled(False) is None  # 9 of 20
    breaker = Breaker()
    for skipped in [True] * 10 + [False] * 9:
        assert breaker.scheduled(skipped) is None
    assert breaker.scheduled(False) == "inflight-saturated"  # 10 of 20


def test_latency_growth_compares_the_95th_percentile_to_three_times_the_baseline_median():
    def breaker_with(latencies):
        breaker = Breaker()
        reason = None
        for value in [0.1] * 5 + latencies:
            reason = breaker.finished("ok", value) or reason
        return reason

    assert breaker_with([0.3] * 15) is None  # exactly 3x is not above it
    assert breaker_with([0.31] * 15) == "latency-growth"
    # Of 20 results the 95th percentile is the 19th smallest: one outlier is not enough.
    assert breaker_with([0.1] * 14 + [5.0]) is None
    assert breaker_with([0.1] * 13 + [5.0] * 2) == "latency-growth"


def test_a_very_fast_baseline_is_floored_so_jitter_is_not_a_trip():
    breaker = Breaker()
    reason = None
    for value in [0.001] * 5 + [0.14] * 5:
        reason = breaker.finished("ok", value) or reason
    assert reason is None
    breaker = Breaker()
    for value in [0.001] * 5 + [0.16] * 5:
        reason = breaker.finished("ok", value) or reason
    assert reason == "latency-growth"
