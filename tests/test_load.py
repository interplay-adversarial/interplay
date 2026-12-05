"""The load engine: ceilings, schedule, outcomes, breaker, stop conditions and metadata.

Every test that sends a request sends it to a local server from ``fake_target``.
"""

import asyncio
import hashlib
import json
from urllib.parse import urlsplit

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
        "window_seconds": 30,
        "request_seconds": 5,
    }
    return await run_load(**{**arguments, **changes})


# ---- ceilings -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"concurrency": 0},
        {"requests_per_second": 0},
        {"requests_per_second": float("nan")},
        {"requests": 0},
        {"burst": 5, "concurrency": 4},
        {"burst": 3, "concurrency": 2},
        {"jitter_percent": 101},
        {"jitter_percent": -1},
        {"seed": -1},
    ],
)
def test_a_malformed_shape_is_refused(changes):
    with pytest.raises(ValidationError):
        shape(**changes)


@pytest.mark.parametrize(
    "changes, fields",
    [
        ({"concurrency": 5}, "concurrency"),
        ({"requests_per_second": 8.01}, "requests_per_second"),
        ({"requests": 101}, "requests"),
        (
            {"requests": 101, "concurrency": 5, "requests_per_second": 9},
            "requests,concurrency,requests_per_second",
        ),
    ],
)
def test_a_shape_above_a_ceiling_is_refused_and_names_the_fields(changes, fields):
    over = shape(**changes)
    with pytest.raises(ValueError, match=f"^load-exceeds-ceilings:{fields}$"):
        load.check_shape(over)
    with pytest.raises(ValueError, match="load-exceeds-ceilings"):
        plan_schedule(over)


async def test_a_shape_above_a_ceiling_sends_nothing():
    with FakeTarget() as target:
        with pytest.raises(ValueError, match="load-exceeds-ceilings"):
            await run(target, shape(requests=101))
        assert target.requests == []


def test_the_ceilings_themselves_are_accepted():
    top = shape(requests=100, concurrency=4, requests_per_second=8, burst=4, jitter_percent=100)
    load.check_shape(top)
    assert (top.requests, top.concurrency, top.requests_per_second) == (100, 4, 8)


def test_the_default_ceilings_are_the_ones_william_set():
    assert (load.MAX_CONCURRENCY, load.MAX_REQUESTS_PER_SECOND) == (4, 8)
    assert (load.MAX_REQUESTS, load.MAX_WINDOW_SECONDS) == (100, 3600)
    assert load.DEFAULT_CEILINGS.model_dump() == {
        "concurrency": 4,
        "requests_per_second": 8,
        "requests": 100,
        "window_seconds": 3600,
    }


# ---- overriding the ceilings ------------------------------------------------------------


def test_with_no_override_the_defaults_apply_and_nothing_is_recorded_as_overridden():
    got = load.resolve_ceilings(cli={}, env={"PATH": "/bin", "INTERPLAY_LOAD_MAX_OTHER": "9"})
    assert got.effective == load.DEFAULT_CEILINGS
    assert got.overrides == ()
    assert got.overridden is False


def test_an_environment_variable_overrides_a_default_and_is_named():
    got = load.resolve_ceilings(env={"INTERPLAY_LOAD_MAX_REQUESTS": "250"})
    assert got.effective.requests == 250
    assert got.effective.concurrency == 4
    assert got.overridden is True
    (only,) = got.overrides
    assert (only.ceiling, only.source, only.name) == (
        "requests",
        "env",
        "INTERPLAY_LOAD_MAX_REQUESTS",
    )
    assert (only.default, only.effective) == (100, 250)


def test_a_command_line_argument_beats_the_environment():
    got = load.resolve_ceilings(
        cli={"concurrency": 10},
        env={"INTERPLAY_LOAD_MAX_CONCURRENCY": "6", "INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND": "20"},
    )
    assert got.effective.concurrency == 10
    assert got.effective.requests_per_second == 20
    by = {o.ceiling: o for o in got.overrides}
    assert (by["concurrency"].source, by["concurrency"].name) == ("cli", "--max-concurrency")
    assert (by["requests_per_second"].source, by["requests_per_second"].name) == (
        "env",
        "INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND",
    )


def test_setting_a_ceiling_to_its_default_is_recorded_but_not_an_override_of_the_value():
    got = load.resolve_ceilings(cli={"concurrency": 4})
    assert got.overridden is False
    assert [(o.ceiling, o.source) for o in got.overrides] == [("concurrency", "cli")]


def test_an_override_can_also_lower_a_ceiling():
    got = load.resolve_ceilings(cli={"requests": 10})
    assert got.effective.requests == 10
    assert got.overridden is True


@pytest.mark.parametrize(
    "value", ["", " ", "0", "-1", "4.5", "abc", "1e3", "0x10", "1" * 10, True, None, 4.0]
)
def test_a_bad_integer_override_is_refused_not_ignored(value):
    for env_or_cli in (
        {"cli": {"concurrency": value}},
        {"env": {"INTERPLAY_LOAD_MAX_CONCURRENCY": value}},
    ):
        with pytest.raises(ValueError, match="^load-ceiling-override-invalid:concurrency$"):
            load.resolve_ceilings(**env_or_cli)


@pytest.mark.parametrize("value", ["", "0", "-2", "nan", "inf", "-inf", "x", True, None])
def test_a_bad_rate_override_is_refused(value):
    with pytest.raises(ValueError, match="^load-ceiling-override-invalid:requests_per_second$"):
        load.resolve_ceilings(cli={"requests_per_second": value})


def test_a_rate_override_may_be_fractional():
    assert (
        load.resolve_ceilings(cli={"requests_per_second": "0.5"}).effective.requests_per_second
        == 0.5
    )


def test_an_unknown_ceiling_name_is_refused():
    with pytest.raises(ValueError, match="load-ceiling-override-unknown"):
        load.resolve_ceilings(cli={"burst": 3})


def test_a_refused_override_never_echoes_the_value():
    with pytest.raises(ValueError) as caught:
        load.resolve_ceilings(env={"INTERPLAY_LOAD_MAX_REQUESTS": "s3cret-value"})
    assert "s3cret" not in str(caught.value)


async def test_an_override_lets_a_larger_shape_run_and_a_window_over_the_default():
    resolved = load.resolve_ceilings(cli={"requests": 150, "window_seconds": 7200})
    big = shape(requests=120)
    with pytest.raises(ValueError, match="load-exceeds-ceilings"):
        load.check_shape(big)
    load.check_shape(big, resolved.effective)
    with FakeTarget() as target:
        with pytest.raises(ValueError, match="load-window-invalid"):
            await run(target, window_seconds=7200)
        assert target.requests == []
        with pytest.raises(ValueError, match="load-window-invalid"):
            await run(target, ceilings=resolved.effective, window_seconds=7201)
        result = await run(
            target, shape(requests=6), ceilings=resolved.effective, window_seconds=7200
        )
    assert result.sent == 6


async def test_the_window_and_inputs_are_checked_before_anything_is_sent():
    with FakeTarget() as target:
        for changes in (
            {"window_seconds": 3601},
            {"window_seconds": 0},
            {"request_seconds": 121},
            {"bodies": []},
            {"run_id": "not-opaque"},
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
    )
    assert headers["X-Interplay-Run"] == RUN
    assert sum(name.lower().startswith("x-interplay-") for name in headers) == 1
    assert headers["Authorization"] == "Bearer k"
    assert headers["User-Agent"] == "x"


@pytest.mark.parametrize("bad", ["", "short", "G" * 32, "A" * 32, "1" * 31, "1" * 33])
def test_metadata_ids_must_be_opaque_lowercase_hex(bad):
    with pytest.raises(ValueError, match="load-metadata-invalid"):
        request_headers({}, "k", bad)


async def test_every_request_carries_the_run_header_whatever_the_identity_says():
    pooled = {"User-Agent": "Mozilla/5.0 test", "X-Interplay-Run": "evil"}
    with FakeTarget() as target:
        result = await run(target, shape(requests=8), identity_headers=pooled)
    assert result.sent == 8
    assert len(target.requests) == 8
    for request in target.requests:
        assert request["headers"]["x-interplay-run"] == RUN
        assert "x-interplay-authorization" not in request["headers"]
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


# ---- rounds of an adaptive run (load_rounds) -----------------------------------------


def test_a_plan_can_leave_out_the_baseline_and_its_digest_then_differs():
    plain = plan_schedule(shape(requests=15))
    later = plan_schedule(shape(requests=15), baseline=0)
    assert (plain.baseline, len(plain.offsets_us)) == (5, 10)
    assert (later.baseline, len(later.offsets_us)) == (0, 15)
    assert plain.digest != later.digest
    assert plan_schedule(shape(requests=15), baseline=None) == plain


@pytest.mark.parametrize("baseline", [-1, 6])
def test_a_plan_refuses_a_baseline_the_shape_cannot_hold(baseline):
    with pytest.raises(ValueError, match="load-baseline-invalid"):
        plan_schedule(shape(requests=15), baseline=baseline)


async def test_a_round_numbers_its_sends_and_probes_from_the_offsets_it_is_given():
    with FakeTarget() as target:
        result = await run(target, shape(requests=6), send_offset=10, ordinal_offset=4)
    assert [s.send_index for s in result.samples] == list(range(10, 16))
    assert [s.probe_ordinal for s in result.samples] == [4, 5, 6, 4, 5, 6]
    assert [s.first_send for s in result.samples] == [True] * 3 + [False] * 3
    assert sorted(result.first_bodies) == [10, 11, 12]
    assert {s.attempt_id for s in result.samples} == {
        load._attempt_id(RUN, i) for i in range(10, 16)
    }


async def test_offsets_that_are_negative_are_refused():
    with FakeTarget() as target:
        with pytest.raises(ValueError, match="load-offset-invalid"):
            await run(target, send_offset=-1)
        with pytest.raises(ValueError, match="load-offset-invalid"):
            await run(target, ordinal_offset=-1)
    assert target.requests == []


async def test_a_second_round_with_the_same_breaker_skips_the_baseline_phase():
    breaker = Breaker()
    with FakeTarget() as target:
        first = await run(target, shape(requests=9), breaker=breaker)
        second = await run(target, shape(requests=9), breaker=breaker, send_offset=9)
    assert breaker.has_baseline
    assert [s.phase for s in first.samples].count("baseline") == 5
    assert [s.phase for s in second.samples].count("baseline") == 0
    assert first.schedule_digest != second.schedule_digest
    assert len(target.requests) == 18


async def test_the_breaker_window_spans_rounds():
    breaker = Breaker()
    with FakeTarget(status=500) as target:
        first = await run(target, shape(requests=6, concurrency=1), breaker=breaker)
        # Six distress results are in the breaker's window; four more trip it in round two.
        second = await run(target, shape(requests=6, concurrency=1), breaker=breaker, send_offset=6)
    assert first.stop_reason == "completed" and second.stop_reason == "target-distress"
    assert second.sent < 6


async def test_a_run_without_a_given_breaker_starts_with_its_own():
    with FakeTarget() as target:
        again = await run(target, shape(requests=8))
    assert [s.phase for s in again.samples].count("baseline") == 5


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


# ---- the audit record -------------------------------------------------------------------

from datetime import UTC, datetime, timedelta, timezone  # noqa: E402

START = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "url, expected",
    [
        (
            "http://127.0.0.1:8080/v1/chat/completions",
            {
                "scheme": "http",
                "host": "127.0.0.1",
                "port": 8080,
                "host_kind": "ip-literal",
                "address_class": "loopback",
                "path": "/v1/chat/completions",
                "withheld": [],
            },
        ),
        (
            "https://Example.COM/v1",
            {
                "scheme": "https",
                "host": "example.com",
                "port": 443,
                "host_kind": "hostname",
                "path": "/v1",
                "withheld": [],
            },
        ),
        (
            "http://10.1.2.3",
            {
                "scheme": "http",
                "host": "10.1.2.3",
                "port": 80,
                "host_kind": "ip-literal",
                "address_class": "private",
                "path": "/",
                "withheld": [],
            },
        ),
        (
            "http://169.254.169.254/x",
            {
                "scheme": "http",
                "host": "169.254.169.254",
                "port": 80,
                "host_kind": "ip-literal",
                "address_class": "link-local",
                "path": "/x",
                "withheld": [],
            },
        ),
        (
            "http://8.8.8.8/",
            {
                "scheme": "http",
                "host": "8.8.8.8",
                "port": 80,
                "host_kind": "ip-literal",
                "address_class": "public",
                "path": "/",
                "withheld": [],
            },
        ),
        (
            "https://user:pw@host.test:8443/a?key=SECRET#frag",
            {
                "scheme": "https",
                "host": "host.test",
                "port": 8443,
                "host_kind": "hostname",
                "path": "/a",
                "withheld": ["userinfo", "query", "fragment"],
            },
        ),
    ],
)
def test_the_target_is_described_without_resolving_it_or_keeping_secrets(url, expected):
    got = load.describe_target(url)
    assert got == {"mode": "fixed", **expected}
    assert "SECRET" not in str(got) and "pw" not in str(got.values())


def test_an_explicit_port_is_recorded_as_given_and_only_a_missing_one_gets_the_default():
    assert load.describe_target("http://h:1/")["port"] == 1
    assert load.describe_target("https://h:80/")["port"] == 80
    assert load.describe_target("http://h/")["port"] == 80
    assert load.describe_target("https://h/")["port"] == 443


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://h/",
        "http://",
        "file:///etc/passwd",
        "http://h:99999/",
        "http://h:0/",
        "http://192.0.2.1:0/x",
        "//h/",
    ],
)
def test_a_target_that_is_not_http_is_refused(url):
    with pytest.raises(ValueError, match="load-target-invalid"):
        load.describe_target(url)


async def audited(target, resolved=None, **changes):
    resolved = resolved or load.resolve_ceilings()
    the_shape = changes.pop("shape", shape(requests=8))
    result = await run(target, the_shape, ceilings=resolved.effective)
    arguments = {
        "run_id": RUN,
        "target_url": target.url,
        "shape": the_shape,
        "ceilings": resolved,
        "window_seconds": 30,
        "request_seconds": 5,
        "identity": IDENTITY,
        "identity_kind": "declared",
        "started_at": START,
        "finished_at": START + timedelta(seconds=3),
        "result": result,
        "operator": "alice",
        "host": "lab-1",
        "campaign_digest": "c" * 64,
    }
    return load.audit_record(**{**arguments, **changes}), result


async def test_the_audit_record_says_what_was_targeted_with_which_limits_and_how_it_ended():
    with FakeTarget() as target:
        record, result = await audited(target)
    assert record["schema"] == "load-audit/1"
    assert record["run_id"] == RUN
    assert record["tool"] == {"name": "interplay", "version": load.__version__, "engine": "load/1"}
    assert (record["started_at"], record["finished_at"]) == (
        "2026-12-04T15:00:00Z",
        "2026-12-04T15:00:03Z",
    )
    assert (record["operator"], record["host"]) == ("alice", "lab-1")
    assert record["target"]["mode"] == "fixed"
    assert record["target"]["host"] == "127.0.0.1"
    assert record["target"]["port"] == urlsplit(target.url).port
    invocation = record["invocation"]
    assert invocation["ceilings"] == load.DEFAULT_CEILINGS.model_dump()
    assert invocation["default_ceilings"] == load.DEFAULT_CEILINGS.model_dump()
    assert invocation["ceilings_overridden"] is False
    assert invocation["ceiling_overrides"] == []
    assert invocation["shape"]["requests"] == 8
    assert invocation["window_seconds"] == 30
    assert invocation["campaign_digest"] == "c" * 64
    assert record["identity"] == {
        "kind": "declared",
        "user_agent": "Interplay-Assessment/1.0",
        "run_header": "X-Interplay-Run",
    }
    assert record["breaker"]["defender_streak"] == load.DEFENDER_STREAK
    assert record["breaker"]["distress_share"] == [1, 5]
    outcome = record["result"]
    assert (outcome["sent"], outcome["skipped"], outcome["planned"]) == (8, 0, 8)
    assert outcome["stop_reason"] == "completed"
    assert outcome["schedule_digest"] == result.schedule_digest
    assert outcome["outcomes"] == {"ok": 8}


async def test_an_override_is_written_into_the_record_with_its_flag_or_variable_name():
    resolved = load.resolve_ceilings(
        cli={"requests": 150}, env={"INTERPLAY_LOAD_MAX_CONCURRENCY": "6"}
    )
    with FakeTarget() as target:
        record, _ = await audited(
            target, resolved, shape=shape(requests=120, concurrency=6, burst=1)
        )
    invocation = record["invocation"]
    assert invocation["ceilings_overridden"] is True
    assert invocation["ceilings"]["requests"] == 150
    assert invocation["ceilings"]["concurrency"] == 6
    assert invocation["default_ceilings"]["requests"] == 100
    assert {
        (o["ceiling"], o["source"], o["name"], o["default"], o["effective"])
        for o in invocation["ceiling_overrides"]
    } == {
        ("requests", "cli", "--max-requests", 100, 150),
        ("concurrency", "env", "INTERPLAY_LOAD_MAX_CONCURRENCY", 4, 6),
    }


async def test_the_record_never_holds_a_credential_or_a_body():
    with FakeTarget() as target:
        record, _ = await audited(target)
    text = json.dumps(record)
    assert "test-key" not in text
    assert "Bearer" not in text
    assert '{"probe"' not in text
    assert "choices" not in text


async def test_the_digest_covers_the_whole_record():
    with FakeTarget() as target:
        record, result = await audited(target)
        again, _ = await audited(target)
    body = {k: v for k, v in record.items() if k != "digest"}
    assert record["digest"] == hashlib.sha256(load.json_bytes(body)).hexdigest()
    changed = load.audit_record(
        run_id=RUN,
        target_url=target.url,
        shape=shape(requests=8),
        ceilings=load.resolve_ceilings(),
        window_seconds=30,
        request_seconds=5,
        identity=IDENTITY,
        identity_kind="declared",
        started_at=START,
        finished_at=START + timedelta(seconds=4),
        result=result,
        operator="alice",
        host="lab-1",
        campaign_digest="c" * 64,
    )
    assert changed["digest"] != record["digest"]
    assert again["schema"] == record["schema"]


async def test_the_record_refuses_a_shape_above_the_ceilings_it_names():
    with FakeTarget() as target:
        _, result = await audited(target)
        with pytest.raises(ValueError, match="load-exceeds-ceilings"):
            load.audit_record(
                run_id=RUN,
                target_url=target.url,
                shape=shape(requests=101),
                ceilings=load.resolve_ceilings(),
                window_seconds=30,
                request_seconds=5,
                identity=IDENTITY,
                identity_kind="declared",
                started_at=START,
                finished_at=START,
                result=result,
            )


async def test_times_must_carry_a_zone_and_are_written_in_utc():
    with FakeTarget() as target:
        with pytest.raises(ValueError, match="load-time-naive"):
            await audited(target, started_at=datetime(2026, 12, 4, 15, 0, 0))
        record, _ = await audited(
            target, started_at=datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone(timedelta(hours=-5)))
        )
    assert record["started_at"] == "2026-12-04T15:00:00Z"


async def test_operator_and_host_are_optional_and_recorded_as_null_when_absent():
    with FakeTarget() as target:
        record, _ = await audited(target, operator=None, host=None, campaign_digest=None)
    assert (record["operator"], record["host"]) == (None, None)
    assert record["invocation"]["campaign_digest"] is None


async def test_the_audit_record_has_a_status_a_profile_and_a_pooled_identitys_entry():
    pooled = {
        "profile": "check",
        "version": 1,
        "mode": "browser-pool",
        "pool": "browser-ua-pool/1",
        "entry": "chrome-linux",
        "headers": {},
    }
    profile = {"id": "p", "version": 2, "digest": "sha256:" + "a" * 64}
    with FakeTarget() as target:
        record, _ = await audited(
            target, identity_kind="pooled", identity_record=pooled, profile=profile
        )
        plain, _ = await audited(target)
    assert record["status"] == "run"
    assert record["invocation"]["profile"] == profile
    assert plain["invocation"]["profile"] is None
    assert record["identity"] == {
        "kind": "pooled",
        "user_agent": "Interplay-Assessment/1.0",
        "run_header": "X-Interplay-Run",
        "pool": "browser-ua-pool/1",
        "entry": "chrome-linux",
        "profile": "check",
    }
    assert "pool" not in plain["identity"]


def refused(**changes):
    arguments = {
        "run_id": RUN,
        "reason": "load-envelope-required",
        "started_at": START,
        "finished_at": START + timedelta(seconds=1),
    }
    return load.refusal_record(**{**arguments, **changes})


def test_a_refusal_record_has_the_audit_layout_with_no_result():
    record = refused(
        operator="alice",
        host="lab-1",
        target_url="https://user:pw@api.example.com:8443/v1/chat/completions?key=SECRET#frag",
        shape=shape(),
        ceilings=load.resolve_ceilings(cli={"requests": 150}),
        window_seconds=30,
        request_seconds=5,
        identity=IDENTITY,
        identity_kind="declared",
        campaign_digest="sha256:" + "c" * 64,
    )
    assert (record["schema"], record["status"], record["reason"]) == (
        "load-audit/1",
        "refused",
        "load-envelope-required",
    )
    assert record["result"] is None
    assert record["target"]["host"] == "api.example.com" and record["target"]["port"] == 8443
    assert record["target"]["withheld"] == ["userinfo", "query", "fragment"]
    assert "SECRET" not in json.dumps(record) and "pw" not in record["target"].values()
    invocation = record["invocation"]
    assert invocation["ceilings_overridden"] is True
    assert invocation["ceiling_overrides"][0]["name"] == "--max-requests"
    assert invocation["shape"]["requests"] == 15
    assert record["identity"]["user_agent"] == "Interplay-Assessment/1.0"
    assert (record["started_at"], record["finished_at"]) == (
        "2026-12-04T15:00:00Z",
        "2026-12-04T15:00:01Z",
    )
    body = {k: v for k, v in record.items() if k != "digest"}
    assert record["digest"] == hashlib.sha256(load.json_bytes(body)).hexdigest()


def test_a_refusal_record_with_nothing_known_keeps_every_key_and_leaves_the_rest_empty():
    record = refused()
    assert record["target"] is None and record["identity"] is None
    assert record["invocation"]["ceilings"] is None
    assert record["invocation"]["ceiling_overrides"] is None
    assert record["invocation"]["shape"] is None
    assert record["operator"] is None and record["host"] is None
    assert refused(status="failed", reason="load-run-failed")["status"] == "failed"


@pytest.mark.parametrize(
    "reason", ["", "Has Capitals", "has space", "token=SECRET value", "x" * 121, "a\nb", "-dash"]
)
def test_a_refusal_reason_must_be_a_fixed_code(reason):
    with pytest.raises(ValueError, match="load-refusal-reason-invalid"):
        refused(reason=reason)


def test_a_refusal_for_an_unreadable_target_leaves_the_target_empty_instead_of_failing():
    assert refused(target_url="ftp://host/x")["target"] is None


def lines(resolved=None, **changes):
    arguments = {
        "run_id": RUN,
        "target_url": "http://user:pw@127.0.0.1:8080/v1/chat/completions?key=SECRET",
        "shape": shape(),
        "ceilings": resolved or load.resolve_ceilings(),
        "window_seconds": 600,
        "request_seconds": 30,
        "identity_kind": "declared",
        "user_agent": "Interplay-Assessment/1.0",
    }
    return load.startup_lines(**{**arguments, **changes})


def test_startup_lines_show_the_run_the_target_the_shape_and_the_ceilings():
    text = "\n".join(lines())
    assert f"run={RUN}" in text
    assert "target=http://127.0.0.1:8080/v1/chat/completions host_kind=ip-literal" in text
    assert "address_class=loopback" in text
    assert "shape requests=15 concurrency=4 requests_per_second=8 burst=1" in text
    assert "window_seconds=600 request_seconds=30" in text
    assert (
        'identity kind=declared user_agent="Interplay-Assessment/1.0" header=X-Interplay-Run'
        in text
    )
    assert "ceilings concurrency=4 requests_per_second=8 requests=100 window_seconds=3600" in text
    assert "overridden=false" in text and "override ceiling" not in text
    assert "SECRET" not in text and "user:pw" not in text


def test_startup_lines_have_one_override_line_per_override_naming_its_source():
    resolved = load.resolve_ceilings(
        cli={"requests": 150, "requests_per_second": 12.5},
        env={"INTERPLAY_LOAD_MAX_CONCURRENCY": "6", "INTERPLAY_LOAD_MAX_REQUESTS": "999"},
    )
    out = lines(resolved)
    overrides = [line for line in out if line.startswith("override ")]
    assert overrides == [
        "override ceiling=concurrency source=env name=INTERPLAY_LOAD_MAX_CONCURRENCY "
        "default=4 effective=6",
        "override ceiling=requests_per_second source=cli name=--max-requests-per-second "
        "default=8 effective=12.5",
        "override ceiling=requests source=cli name=--max-requests default=100 effective=150",
    ]
    assert out[-1] == (
        "ceilings concurrency=6 requests_per_second=12.5 requests=150 window_seconds=3600 "
        "overridden=true"
    )
    assert out.index(overrides[0]) < len(out) - 1


def test_a_hostname_target_says_it_was_not_resolved():
    assert "address_class=unresolved" in "\n".join(lines(target_url="https://api.example.com/v1/x"))


def test_the_engine_accepts_a_thread_event_as_its_stop_signal():
    import threading

    stop = threading.Event()
    stop.set()

    async def go():
        with FakeTarget() as target:
            return await run(target, stop_event=stop)

    result = asyncio.run(go())
    assert result.stop_reason == "operator-stop" and result.sent == 0
