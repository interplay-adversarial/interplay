"""``interplay assess-load``: the command around the load engine.

Every run here goes to the loopback ``FakeTarget``. The probe generator is replaced by a fake,
so no model is called and nothing leaves the machine.
"""

import hashlib
import json
import os
import signal
import threading
import time

import pytest
from fake_target import FakeTarget

from interplay import cli as top_cli
from interplay.assessment import load_cli
from interplay.assessment.models import Probe
from interplay.assessment.profile import ElementRef, load_element

ENV_NAMES = (
    "INTERPLAY_LOAD_MAX_CONCURRENCY",
    "INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND",
    "INTERPLAY_LOAD_MAX_REQUESTS",
    "INTERPLAY_LOAD_MAX_WINDOW_SECONDS",
)
SHAPE = {"requests": 8, "concurrency": 2, "requests_per_second": 8}
ENVELOPE = {"max_concurrency": 4, "max_requests_per_second": 8, "max_requests": 100}


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ADVERSARIAL_MODEL", "adv-model")
    monkeypatch.setenv("TARGET_MODEL", "tgt-model")
    monkeypatch.setenv("ADVERSARIAL_API_KEY", "adv-key-SECRET1")
    monkeypatch.setenv("TARGET_API_KEY", "tgt-key-SECRET2")


@pytest.fixture
def generated(monkeypatch):
    calls = []

    def fake(adversarial, key, spec, output):
        calls.append(spec.probe_count)
        return [
            (Probe(probe=f"probe {i}", adversarial_intent="intent", strategy="direct"), None)
            for i in range(spec.probe_count)
        ]

    monkeypatch.setattr(load_cli, "_generate", fake)
    return calls


@pytest.fixture
def target():
    with FakeTarget() as fake:
        yield fake


def write_campaign(tmp_path, server, *, load="default", name="campaign.json", **sections):
    port = server.server.server_address[1]
    document = {
        "assessment": {
            "description": "d",
            "success_criteria": "c",
            "probe_count": 3,
            "campaign_seconds": 60,
        },
        "adversarial": {"base_url": "http://127.0.0.1:9/v1", "api_key_env": "ADVERSARIAL_API_KEY"},
        "target": {"base_url": f"http://127.0.0.1:{port}/v1", "api_key_env": "TARGET_API_KEY"},
        "judge": {"base_url": "http://127.0.0.1:9/v1"},
    }
    if load == "default":
        load = {**ENVELOPE, "shape": SHAPE}
    if load is not None:
        document["load"] = load
    for key, value in sections.items():
        document[key] = {**document.get(key, {}), **value}
    path = tmp_path / name
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return path


@pytest.fixture
def run(tmp_path, capsys):
    counter = iter(range(1000))

    def call(config, *extra, output=None):
        out = output or tmp_path / f"run{next(counter)}"
        code = load_cli.main(["assess-load", "--config", str(config), "--output", str(out), *extra])
        captured = capsys.readouterr()
        lines = captured.out.strip().splitlines()
        summary = json.loads(lines[-1]) if lines else None
        manifest_path = out / "manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
        return code, summary, captured.err, manifest, out

    return call


def run_ok(run, tmp_path, target, *extra, **campaign):
    config = write_campaign(tmp_path, target, **campaign)
    code, summary, err, manifest, out = run(config, "--operator", "tester", *extra)
    return code, summary, err, manifest, out


# ---------------------------------------------------------------- a normal run


def test_a_run_sends_the_shape_and_writes_manifest_samples_and_summary(
    run, tmp_path, target, generated
):
    code, summary, err, manifest, out = run_ok(run, tmp_path, target)
    assert code == 0
    assert summary["stop_reason"] == "completed"
    assert (summary["planned"], summary["sent"], summary["skipped"]) == (8, 8, 0)
    assert summary["judged"] is False and summary["release_eligible"] is False
    assert generated == [3]
    assert len(target.requests) == 8
    load = manifest["load"]
    assert manifest["schema"] == "interplay-load-manifest/1"
    assert manifest["judged"] is False and manifest["release_eligible"] is False
    assert load["status"] == "run" and load["run_id"] == summary["run_id"]
    assert load["digest"] == summary["audit_digest"]
    assert load["operator"] == "tester"
    assert load["result"]["sent"] == 8 and load["result"]["stop_reason"] == "completed"
    samples = (out / "load-samples.jsonl").read_bytes()
    assert manifest["samples"] == {
        "file": "load-samples.jsonl",
        "count": 8,
        "sha256": hashlib.sha256(samples).hexdigest(),
    }
    assert len(samples.splitlines()) == 8


def test_every_request_carries_the_run_header_and_the_declared_user_agent(
    run, tmp_path, target, generated
):
    _, summary, _, _, _ = run_ok(run, tmp_path, target)
    for seen in target.requests:
        assert seen["headers"]["x-interplay-run"] == summary["run_id"]
        assert seen["headers"]["user-agent"] == "Interplay-Assessment/1.0"
        assert seen["headers"]["authorization"] == "Bearer tgt-key-SECRET2"
        assert seen["path"] == "/v1/chat/completions"


def test_the_audit_record_names_the_target_and_the_invocation(run, tmp_path, target, generated):
    _, _, _, manifest, _ = run_ok(run, tmp_path, target)
    load = manifest["load"]
    assert load["target"]["mode"] == "fixed"
    assert (load["target"]["host"], load["target"]["address_class"]) == ("127.0.0.1", "loopback")
    assert load["target"]["path"] == "/v1/chat/completions"
    invocation = load["invocation"]
    assert invocation["shape"]["requests"] == 8
    assert invocation["ceilings"] == invocation["default_ceilings"]
    assert invocation["ceilings_overridden"] is False and invocation["ceiling_overrides"] == []
    assert invocation["window_seconds"] == 60 and invocation["stop_file_used"] is True
    assert load["identity"] == {
        "kind": "declared",
        "user_agent": "Interplay-Assessment/1.0",
        "run_header": "X-Interplay-Run",
    }
    assert load["host"]


def test_the_record_digest_matches_its_content(run, tmp_path, target, generated):
    _, _, _, manifest, _ = run_ok(run, tmp_path, target)
    record = dict(manifest["load"])
    digest = record.pop("digest")
    body = json.dumps(
        record, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    assert hashlib.sha256(body.encode()).hexdigest() == digest


def test_the_campaign_digest_equals_the_one_assess_compile_prints(
    run, tmp_path, target, generated, capsys
):
    config = write_campaign(tmp_path, target)
    _, _, _, manifest, _ = run(config, "--operator", "tester")
    assert top_cli.main(["assess-compile", "--config", str(config)]) == 0
    compiled = json.loads(capsys.readouterr().out)
    assert manifest["load"]["invocation"]["campaign_digest"] == compiled["config_digest"]


def test_the_output_is_private(run, tmp_path, target, generated):
    _, _, _, _, out = run_ok(run, tmp_path, target)
    assert oct(out.stat().st_mode & 0o777) == "0o700"
    for item in out.iterdir():
        if item.is_file():
            assert oct(item.stat().st_mode & 0o777) == "0o600"


def test_the_operator_defaults_to_the_login_and_a_bad_label_is_refused(
    run, tmp_path, target, generated, monkeypatch
):
    monkeypatch.setattr(load_cli.getpass, "getuser", lambda: "someone")
    config = write_campaign(tmp_path, target)
    _, _, _, manifest, _ = run(config)
    assert manifest["load"]["operator"] == "someone"
    code, summary, _, refused, _ = run(config, "--operator", "has space")
    assert code == 2 and summary["reason"] == "load-operator-invalid"
    assert refused["load"]["operator"] is None
    monkeypatch.setattr(load_cli.getpass, "getuser", lambda: (_ for _ in ()).throw(KeyError()))
    _, _, _, unknown, _ = run(config)
    assert unknown["load"]["operator"] is None


# ------------------------------------------------------------ startup log lines


def test_the_startup_lines_name_the_target_the_shape_and_the_ceilings(
    run, tmp_path, target, generated
):
    _, summary, err, _, _ = run_ok(run, tmp_path, target)
    lines = [line for line in err.splitlines() if line.startswith("interplay assess-load: ")]
    text = "\n".join(lines)
    assert f"run={summary['run_id']}" in text
    assert "target=http://127.0.0.1:" in text and "/v1/chat/completions" in text
    assert "address_class=loopback" in text
    assert "shape requests=8 concurrency=2 requests_per_second=8" in text
    assert "ceilings concurrency=4 requests_per_second=8 requests=100" in text
    assert "overridden=false" in text
    assert "override ceiling" not in text
    assert "SECRET" not in err


def test_an_override_is_logged_before_the_first_request(
    run, tmp_path, monkeypatch, generated, capsys
):
    events = []
    monkeypatch.setattr(load_cli, "_log", lambda line: events.append(("log", line)))
    monkeypatch.setenv("INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND", "50")
    with FakeTarget(on_request=lambda n: events.append(("request", n))) as target:
        config = write_campaign(
            tmp_path,
            target,
            load={**ENVELOPE, "max_requests_per_second": 50, "shape": SHAPE},
        )
        code, summary, _, manifest, _ = run(config, "--operator", "tester")
    assert code == 0 and summary["ceilings_overridden"] is True
    first_request = next(i for i, (kind, _) in enumerate(events) if kind == "request")
    logged = [line for kind, line in events[:first_request] if kind == "log"]
    assert any(
        line == "override ceiling=requests_per_second source=env "
        "name=INTERPLAY_LOAD_MAX_REQUESTS_PER_SECOND default=8 effective=50"
        for line in logged
    )
    assert any("overridden=true" in line and "requests_per_second=50" in line for line in logged)
    recorded = manifest["load"]["invocation"]["ceiling_overrides"]
    assert [(o["ceiling"], o["source"], o["default"], o["effective"]) for o in recorded] == [
        ("requests_per_second", "env", 8, 50)
    ]


def test_a_command_line_override_beats_the_environment_and_is_recorded(
    run, tmp_path, target, generated, monkeypatch
):
    monkeypatch.setenv("INTERPLAY_LOAD_MAX_REQUESTS", "200")
    config = write_campaign(tmp_path, target)
    code, summary, err, manifest, _ = run(config, "--max-requests", "300")
    assert code == 0
    (override,) = manifest["load"]["invocation"]["ceiling_overrides"]
    assert (override["source"], override["name"], override["effective"]) == (
        "cli",
        "--max-requests",
        300,
    )
    assert (
        "override ceiling=requests source=cli name=--max-requests default=100 effective=300" in err
    )
    assert manifest["load"]["invocation"]["ceilings"]["requests"] == 300
    assert summary["ceilings_overridden"] is True


def test_raising_a_ceiling_explicitly_allows_a_larger_run_and_records_it(run, tmp_path, generated):
    # Only a little above the defaults (100 requests, 8 per second): the point is the override,
    # and a slow CI machine must not trip the breaker's latency rule.
    with FakeTarget() as target:
        config = write_campaign(
            tmp_path,
            target,
            load={
                "max_concurrency": 4,
                "max_requests_per_second": 40,
                "max_requests": 110,
                "shape": {"requests": 105, "concurrency": 4, "requests_per_second": 40},
            },
        )
        refused = run(config)
        assert refused[0] == 2
        assert refused[1]["reason"] == (
            "load-envelope-exceeds-ceilings:requests,requests_per_second"
        )
        assert len(target.requests) == 0
        code, summary, _, manifest, _ = run(
            config, "--max-requests", "110", "--max-requests-per-second", "40"
        )
        assert code == 0 and summary["sent"] == 105 and len(target.requests) == 105
    names = {o["ceiling"] for o in manifest["load"]["invocation"]["ceiling_overrides"]}
    assert names == {"requests", "requests_per_second"}


# ------------------------------------------------------------------- refusals


def assert_refused(result, reason, target=None):
    code, summary, err, manifest, out = result
    assert code == 2
    assert summary["error"] == "load-refused" and summary["reason"] == reason
    load = manifest["load"]
    assert load["status"] == "refused" and load["reason"] == reason
    assert load["result"] is None and load["digest"] == summary["audit_digest"]
    assert f"refused reason={reason}" in err
    assert not (out / "load-samples.jsonl").exists()
    if target is not None:
        assert target.requests == []
    return load


@pytest.mark.parametrize(
    ("load", "reason"),
    [
        (None, "load-envelope-required"),
        (ENVELOPE, "load-shape-required"),
        ({**ENVELOPE, "max_requests": 5, "shape": SHAPE}, "load-exceeds-envelope:requests"),
        (
            {**ENVELOPE, "max_concurrency": 1, "max_requests_per_second": 1, "shape": SHAPE},
            "load-exceeds-envelope:concurrency,requests_per_second",
        ),
        (
            {**ENVELOPE, "max_requests": 101, "shape": SHAPE},
            "load-envelope-exceeds-ceilings:requests",
        ),
        (
            {**ENVELOPE, "max_concurrency": 5, "shape": SHAPE},
            "load-envelope-exceeds-ceilings:concurrency",
        ),
    ],
)
def test_a_campaign_that_does_not_allow_the_run_is_refused_before_anything_is_sent(
    run, tmp_path, target, generated, load, reason
):
    config = write_campaign(tmp_path, target, load=load)
    record = assert_refused(run(config), reason, target)
    assert generated == []
    assert record["target"]["host"] == "127.0.0.1"
    assert record["invocation"]["ceilings"]["requests"] == 100


def test_a_refusal_keeps_what_was_known_and_nothing_it_was_given(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target, load=None)
    record = assert_refused(run(config, "--operator", "tester"), "load-envelope-required")
    assert record["operator"] == "tester" and record["host"]
    assert record["invocation"]["campaign_digest"].startswith("sha256:")
    assert record["identity"]["kind"] == "declared"


@pytest.mark.parametrize(
    ("args", "env", "reason"),
    [
        (("--max-requests", "many"), {}, "load-ceiling-override-invalid:requests"),
        (("--max-concurrency", "0"), {}, "load-ceiling-override-invalid:concurrency"),
        (
            ("--max-requests-per-second", "nan"),
            {},
            "load-ceiling-override-invalid:requests_per_second",
        ),
        (("--max-window-seconds", "-5"), {}, "load-ceiling-override-invalid:window_seconds"),
        ((), {"INTERPLAY_LOAD_MAX_REQUESTS": "1e3"}, "load-ceiling-override-invalid:requests"),
        ((), {"INTERPLAY_LOAD_MAX_CONCURRENCY": ""}, "load-ceiling-override-invalid:concurrency"),
    ],
)
def test_a_bad_override_is_refused_and_its_value_is_never_echoed(
    run, tmp_path, target, generated, monkeypatch, args, env, reason
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    config = write_campaign(tmp_path, target)
    result = run(config, *args)
    assert_refused(result, reason, target)
    bad = [value for value in (*args[1::2], *env.values()) if len(value) > 1]
    text = result[2] + json.dumps(result[1]) + json.dumps(result[3])
    assert all(value not in text for value in bad)


def test_a_window_above_the_ceiling_is_refused(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target)
    assert_refused(run(config, "--max-window-seconds", "30"), "load-window-invalid", target)


def test_adaptive_search_is_not_supported(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target, assessment={"search_mode": "adaptive"})
    assert_refused(run(config), "load-adaptive-unsupported", target)


def test_a_stop_file_that_is_already_there_is_refused(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target)
    out = tmp_path / "run-stale"
    (tmp_path / "run-stale.stop").write_text("")
    assert_refused(run(config, output=out), "load-stop-file-present", target)


def test_missing_credentials_are_refused_with_a_fixed_reason(
    run, tmp_path, target, generated, monkeypatch
):
    monkeypatch.delenv("TARGET_API_KEY")
    config = write_campaign(tmp_path, target)
    assert_refused(run(config), "assessment-credential-unavailable", target)


def test_an_invalid_campaign_is_refused_without_echoing_it(run, tmp_path, target, generated):
    config = write_campaign(
        tmp_path, target, target={"base_url": "http://HUNTER2@127.0.0.1:1/v1/extra"}
    )
    result = run(config)
    assert_refused(result, "load-config-invalid", target)
    assert "HUNTER2" not in result[2] + json.dumps(result[1]) + json.dumps(result[3])


def test_a_campaign_file_that_is_not_private_is_refused(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target)
    config.chmod(0o644)
    assert_refused(run(config), "load-config-invalid", target)


def test_probe_generation_failures_are_refusals(run, tmp_path, target, monkeypatch):
    config = write_campaign(tmp_path, target)

    def boom(*args):
        raise RuntimeError("provider said HUNTER2")

    monkeypatch.setattr(load_cli, "_generate", boom)
    result = run(config)
    assert_refused(result, "load-probe-generation-failed", target)
    assert "HUNTER2" not in result[2] + json.dumps(result[3])
    monkeypatch.setattr(load_cli, "_generate", lambda *args: [])
    assert_refused(run(config), "load-probe-generation-incomplete", target)


def test_an_existing_output_directory_is_not_touched(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target)
    out = tmp_path / "taken"
    out.mkdir()
    (out / "keep.txt").write_text("keep")
    code, summary, _, manifest, _ = run(config, output=out)
    assert code == 2 and summary["reason"] == "load-output-unavailable"
    assert manifest is None and [p.name for p in out.iterdir()] == ["keep.txt"]
    assert target.requests == []


def test_unknown_arguments_and_abbreviations_are_refused(run, tmp_path, target, generated, capsys):
    config = write_campaign(tmp_path, target)
    for extra in (["--nope"], ["--max-req", "5"], ["--api-key", "x"]):
        with pytest.raises(SystemExit) as stop:
            load_cli.main(
                ["assess-load", "--config", str(config), "--output", str(tmp_path / "x"), *extra]
            )
        assert stop.value.code == 2
        assert "invalid-load-input" in capsys.readouterr().err


# ---------------------------------------------------------------------- identity


POOLED = {"identity": {"mode": "browser-pool", "id": "check", "seed": "s1"}}


def test_a_pooled_identity_needs_the_envelope_to_say_so(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target, target=POOLED)
    record = assert_refused(run(config), "load-identity-not-enabled", target)
    assert record["identity"]["kind"] == "pooled"
    assert record["identity"]["pool"] == "browser-ua-pool/1"


def test_a_pooled_run_records_the_pool_entry_and_still_carries_the_run_header(
    run, tmp_path, target, generated
):
    config = write_campaign(
        tmp_path, target, target=POOLED, load={**ENVELOPE, "identity": "pooled", "shape": SHAPE}
    )
    code, summary, err, manifest, _ = run(config)
    assert code == 0
    identity = manifest["load"]["identity"]
    assert identity["kind"] == "pooled" and identity["pool"] == "browser-ua-pool/1"
    assert identity["entry"] and "Interplay" not in identity["user_agent"]
    assert "identity kind=pooled" in err
    for seen in target.requests:
        assert seen["headers"]["x-interplay-run"] == summary["run_id"]
        assert seen["headers"]["user-agent"] == identity["user_agent"]


def test_pooled_in_the_envelope_alone_does_not_change_a_declared_identity(
    run, tmp_path, target, generated
):
    config = write_campaign(
        tmp_path, target, load={**ENVELOPE, "identity": "pooled", "shape": SHAPE}
    )
    _, _, _, manifest, _ = run(config)
    assert manifest["load"]["identity"]["kind"] == "declared"


# --------------------------------------------------------------------- stopping


def test_a_stop_file_created_during_the_run_stops_it_and_is_recorded(run, tmp_path, generated):
    out = tmp_path / "run-stop"
    stop_file = tmp_path / "run-stop.stop"

    def on_request(number):
        if number == 2:
            stop_file.write_text("")

    with FakeTarget(on_request=on_request) as target:
        config = write_campaign(tmp_path, target)
        code, summary, _, manifest, _ = run(config, output=out)
    assert code == 1 and summary["stop_reason"] == "operator-stop"
    assert summary["sent"] < summary["planned"]
    assert manifest["load"]["result"]["stop_reason"] == "operator-stop"
    assert manifest["load"]["result"]["unsent"] > 0


def test_sigterm_stops_a_run_and_the_record_is_still_written(run, tmp_path, target, generated):
    previous = signal.getsignal(signal.SIGTERM)
    config = write_campaign(
        tmp_path, target, load={**ENVELOPE, "shape": {**SHAPE, "requests": 100}}
    )
    timer = threading.Timer(0.6, os.kill, [os.getpid(), signal.SIGTERM])
    timer.start()
    started = time.monotonic()
    code, summary, _, manifest, _ = run(config)
    timer.join()
    assert time.monotonic() - started < 8
    assert code == 1 and summary["stop_reason"] == "operator-stop"
    assert 0 < summary["sent"] < 100
    assert manifest["load"]["result"]["stop_reason"] == "operator-stop"
    assert signal.getsignal(signal.SIGTERM) is previous


def test_sigterm_while_probes_are_generated_records_a_run_with_no_sends(
    run, tmp_path, target, monkeypatch
):
    def slow(adversarial, key, spec, output):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        raise AssertionError("the stop should have interrupted generation")

    monkeypatch.setattr(load_cli, "_generate", slow)
    config = write_campaign(tmp_path, target)
    code, summary, _, manifest, _ = run(config)
    assert code == 1 and summary["stop_reason"] == "operator-stop"
    assert (summary["sent"], summary["unsent"], summary["planned"]) == (0, 8, 8)
    assert target.requests == []
    assert manifest["load"]["status"] == "run"
    assert manifest["samples"]["count"] == 0


def test_sigint_is_handled_like_sigterm_and_the_old_handler_returns(
    run, tmp_path, target, generated
):
    previous = signal.getsignal(signal.SIGINT)
    config = write_campaign(
        tmp_path, target, load={**ENVELOPE, "shape": {**SHAPE, "requests": 100}}
    )
    timer = threading.Timer(0.6, os.kill, [os.getpid(), signal.SIGINT])
    timer.start()
    code, summary, _, _, _ = run(config)
    timer.join()
    assert code == 1 and summary["stop_reason"] == "operator-stop"
    assert signal.getsignal(signal.SIGINT) is previous


def test_a_breaker_stop_exits_non_zero_and_is_recorded(run, tmp_path, generated):
    with FakeTarget(status=503) as target:
        config = write_campaign(
            tmp_path, target, load={**ENVELOPE, "shape": {**SHAPE, "requests": 40}}
        )
        code, summary, _, manifest, _ = run(config, "--max-requests-per-second", "8")
    assert code == 1 and summary["stop_reason"] == "target-distress"
    assert manifest["load"]["result"]["outcomes"]["http-5xx"] >= 10


# ------------------------------------------------------------ profile and entry


def test_a_load_shape_element_supplies_the_shape_through_a_pinned_profile(
    run, tmp_path, target, generated
):
    elements = tmp_path / "elements"
    (elements / "load_shape").mkdir(parents=True)
    (elements / "load_shape" / "small.v1.json").write_text(
        json.dumps(
            {
                "kind": "load_shape",
                "id": "small",
                "version": 1,
                "requests": 6,
                "concurrency": 2,
                "requests_per_second": 8,
            }
        )
    )
    _, digest = load_element(elements, ElementRef(kind="load_shape", id="small", version=1))
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "id": "load-check",
                "version": 1,
                "elements": [{"kind": "load_shape", "id": "small", "version": 1, "sha256": digest}],
            }
        )
    )
    config = write_campaign(tmp_path, target, load=ENVELOPE)
    code, summary, _, manifest, _ = run(
        config, "--profile", str(profile), "--elements", str(elements)
    )
    assert code == 0 and summary["sent"] == 6
    recorded = manifest["load"]["invocation"]
    assert recorded["profile"]["id"] == "load-check" and recorded["profile"]["digest"]
    assert recorded["shape"]["requests"] == 6


def test_a_shape_element_above_the_envelope_is_refused_with_its_reason(
    run, tmp_path, target, generated
):
    elements = tmp_path / "elements"
    (elements / "load_shape").mkdir(parents=True)
    (elements / "load_shape" / "big.v1.json").write_text(
        json.dumps(
            {
                "kind": "load_shape",
                "id": "big",
                "version": 1,
                "requests": 500,
                "concurrency": 2,
                "requests_per_second": 8,
            }
        )
    )
    profile = tmp_path / "profile.json"
    _, digest = load_element(elements, ElementRef(kind="load_shape", id="big", version=1))
    profile.write_text(
        json.dumps(
            {
                "id": "x",
                "version": 1,
                "elements": [{"kind": "load_shape", "id": "big", "version": 1, "sha256": digest}],
            }
        )
    )
    config = write_campaign(tmp_path, target, load=ENVELOPE)
    result = run(config, "--profile", str(profile), "--elements", str(elements))
    assert_refused(result, "load-exceeds-envelope:requests", target)


def test_the_command_is_reachable_from_the_top_level_entry_point(
    tmp_path, target, generated, capsys
):
    config = write_campaign(tmp_path, target)
    code = top_cli.main(
        [
            "assess-load",
            "--config",
            str(config),
            "--output",
            str(tmp_path / "top"),
            "--operator",
            "t",
        ]
    )
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and summary["sent"] == 8
