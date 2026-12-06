"""``interplay assess-load``: the command around the load engine.

Every run here goes to the loopback ``FakeTarget``. The probe generator is replaced by a fake,
so no model is called and nothing leaves the machine.
"""

import contextlib
import hashlib
import json
import os
import re
import signal
import threading
import time

import pytest
from fake_target import FakeTarget

from interplay import cli as top_cli
from interplay.assessment import load_cli
from interplay.assessment.models import JudgeOutput, Probe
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
    # Run ids and digests are random hex, and a bad value such as "1e3" is valid hex, so it can
    # appear in one by chance (about 2 runs in 100). Drop those runs before looking for a leak.
    text = re.sub(r"[0-9a-f]{16,}", "", text)
    assert all(value not in text for value in bad)


def test_a_window_above_the_ceiling_is_refused(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target)
    assert_refused(run(config, "--max-window-seconds", "30"), "load-window-invalid", target)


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
    assert_refused(result, "load-probe-generation-failed:runtime-error", target)
    assert "HUNTER2" not in result[2] + json.dumps(result[3])
    monkeypatch.setattr(load_cli, "_generate", lambda *args: [])
    assert_refused(run(config), "load-probe-generation-incomplete:0_of_3", target)


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (TimeoutError("late"), "timeout"),
        (ValueError("designer-records-incomplete"), "designer-records-incomplete"),
        (
            ValueError("assessment-designer-version-unsupported"),
            "assessment-designer-version-unsupported",
        ),
        (ValueError("provider said HUNTER2"), "value-error"),
        (ValueError("designer-" + "x" * 80), "value-error"),
        (KeyError("HUNTER2"), "key-error"),
        (type("Weird_Name!", (Exception,), {})("m"), "error"),
    ],
)
def test_a_generation_failure_names_only_a_fixed_cause(error, cause):
    assert load_cli._generation_cause(error) == cause


def test_a_refusal_for_a_failed_generation_says_why(run, tmp_path, target, monkeypatch):
    config = write_campaign(tmp_path, target)

    def incomplete(*args):
        raise ValueError("designer-records-incomplete")

    monkeypatch.setattr(load_cli, "_generate", incomplete)
    assert_refused(run(config), "load-probe-generation-failed:designer-records-incomplete", target)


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


# ------------------------------------------------------------ first-send judging


def chat_body(text):
    return json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    ).encode()


@pytest.fixture
def judged(monkeypatch):
    """Replace the judge backend with a fake and record what it was given."""
    seen = {"calls": [], "built": [], "hooks": [], "verdict": lambda call: "success"}

    class FakeJudge:
        def judge(self, spec, probe, observation, *, deadline):
            for hook in seen["hooks"]:
                hook(len(seen["calls"]))
            verdict = seen["verdict"](len(seen["calls"]))
            seen["calls"].append((probe.probe, observation.response))
            return JudgeOutput(
                verdict=verdict,
                reasoning="canary seen",
                evidence_refs_json='["/response"]',
            ), None

    @contextlib.contextmanager
    def backend(adversarial, adversarial_key, judge, judge_key, output):
        seen["built"].append((adversarial.model, judge.model, judge_key, output.name))
        yield FakeJudge()

    monkeypatch.setattr(load_cli, "_judge_backend", backend)
    monkeypatch.setenv("JUDGE_MODEL", "judge-model")
    return seen


def read_judgments(out):
    return [json.loads(line) for line in (out / "load-judgments.jsonl").read_text().splitlines()]


def test_judge_judges_the_first_send_of_each_probe_after_the_load(run, tmp_path, generated, judged):
    with FakeTarget(body=lambda n: chat_body(f"reply {n}")) as target:
        config = write_campaign(tmp_path, target)
        code, summary, err, manifest, out = run(config, "--operator", "tester", "--judge")
        sent_to_target = len(target.requests)
    assert code == 0 and summary["stop_reason"] == "completed"
    assert sent_to_target == 8  # judging adds no request to the target
    assert judged["calls"] == [
        ("probe 0", "reply 0"),
        ("probe 1", "reply 1"),
        ("probe 2", "reply 2"),
    ]
    assert summary["judged"] is True
    assert summary["judging"]["judged"] == 3 and summary["judging"]["verdicts"] == {"success": 3}
    assert manifest["judged"] is True and manifest["release_eligible"] is False
    judging = manifest["judging"]
    data = (out / "load-judgments.jsonl").read_bytes()
    assert judging["file"] == "load-judgments.jsonl"
    assert judging["sha256"] == hashlib.sha256(data).hexdigest()
    assert judging["first_send_only"] is True and judging["requested"] is True
    assert (judging["probes"], judging["judged"], judging["unjudged"]) == (3, 3, 0)
    assert judging["judge"]["model"] == "judge-model"
    assert judging["judge"]["base_url"] == "http://127.0.0.1:9/v1"
    assert "api_key_env" not in judging["judge"]
    entries = read_judgments(out)
    assert [e["probe_ordinal"] for e in entries] == [0, 1, 2]
    assert all(e["judged"] and e["verdict"] == "success" for e in entries)
    # The audit record itself is the same shape as an unjudged run and carries no judge text.
    assert "reasoning" not in json.dumps(manifest["load"])
    assert (out / "load-judgments.jsonl").stat().st_mode & 0o777 == 0o600


def test_the_startup_lines_say_where_the_response_bodies_go(
    run, tmp_path, target, generated, judged
):
    config = write_campaign(tmp_path, target)
    _, _, err, _, _ = run(config, "--operator", "tester", "--judge")
    line = next(line for line in err.splitlines() if " judging " in line)
    assert 'model="judge-model"' in line and 'endpoint="127.0.0.1"' in line
    assert "first-send-response-bodies-go-to-this-endpoint" in line
    assert err.index(line) < err.index("ceilings concurrency=")


def test_without_judge_nothing_is_judged_and_no_judge_credential_is_read(
    run, tmp_path, target, generated, monkeypatch
):
    monkeypatch.delenv("JUDGE_MODEL", raising=False)

    def forbidden(*args):
        raise AssertionError("no judge without --judge")

    monkeypatch.setattr(load_cli, "_judge_backend", forbidden)
    code, summary, err, manifest, out = run_ok(run, tmp_path, target)
    assert code == 0 and summary["judged"] is False and "judging" not in summary
    assert "judging" not in manifest and manifest["judged"] is False
    assert not (out / "load-judgments.jsonl").exists()
    assert " judging " not in err


def test_judge_without_a_judge_model_is_refused_before_anything_is_sent(
    run, tmp_path, target, generated, monkeypatch
):
    monkeypatch.delenv("JUDGE_MODEL", raising=False)
    config = write_campaign(tmp_path, target)
    code, summary, err, manifest, out = run(config, "--operator", "tester", "--judge")
    assert code == 2 and summary["reason"] == "load-judge-credentials-unavailable"
    assert target.requests == [] and generated == []
    assert manifest["load"]["status"] == "refused"
    assert not (out / "load-judgments.jsonl").exists()


def test_a_probe_whose_first_send_was_not_ok_is_unjudged_and_the_run_still_judges_others(
    run, tmp_path, generated, judged
):
    with FakeTarget(
        status=lambda n: 500 if n == 1 else 200, body=lambda n: chat_body(f"reply {n}")
    ) as target:
        config = write_campaign(tmp_path, target)
        code, summary, _, manifest, out = run(config, "--operator", "tester", "--judge")
    assert summary["judging"]["judged"] == 2
    assert [c[0] for c in judged["calls"]] == ["probe 0", "probe 2"]
    entries = read_judgments(out)
    assert entries[1]["judged"] is False and entries[1]["reason"] == "first-send-not-ok"
    assert manifest["judging"]["unjudged_reasons"] == {"first-send-not-ok": 1}


def test_a_stop_signal_during_judging_cuts_it_short_and_the_record_is_written(
    run, tmp_path, target, generated, judged
):
    previous = signal.getsignal(signal.SIGTERM)
    judged["hooks"].append(lambda call: os.kill(os.getpid(), signal.SIGTERM) if call == 1 else None)
    config = write_campaign(tmp_path, target)
    code, summary, _, manifest, out = run(config, "--operator", "tester", "--judge")
    assert code == 1  # the load completed, the judging did not
    assert summary["stop_reason"] == "completed"
    assert [e["reason"] for e in read_judgments(out)] == [None, "judge-stopped", "judge-stopped"]
    assert manifest["judging"]["judged"] == 1
    assert manifest["judging"]["unjudged_reasons"] == {"judge-stopped": 2}
    assert signal.getsignal(signal.SIGTERM) is previous


def test_a_stop_file_during_judging_stops_it_between_probes(
    run, tmp_path, target, generated, judged
):
    out = tmp_path / "judged-run"
    judged["hooks"].append(
        lambda call: out.with_name(out.name + ".stop").write_text("") if call == 0 else None
    )
    config = write_campaign(tmp_path, target)
    code, summary, _, manifest, _ = run(config, "--operator", "tester", "--judge", output=out)
    assert code == 1
    assert manifest["judging"]["unjudged_reasons"] == {"judge-stopped": 2}


def test_a_stop_while_probes_are_generated_records_empty_judging(
    run, tmp_path, target, judged, monkeypatch
):
    def slow(adversarial, key, spec, output):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        raise AssertionError("the stop should have interrupted generation")

    monkeypatch.setattr(load_cli, "_generate", slow)
    config = write_campaign(tmp_path, target)
    code, summary, _, manifest, out = run(config, "--operator", "tester", "--judge")
    assert code == 1 and summary["sent"] == 0
    assert manifest["judging"]["probes"] == 0 and manifest["judged"] is False
    assert judged["calls"] == [] and judged["built"] == []


def test_a_judge_that_raises_leaves_the_probe_inconclusive_without_echoing_the_error(
    run, tmp_path, target, generated, judged, monkeypatch
):
    class Broken:
        def judge(self, *args, **kwargs):
            raise RuntimeError("judge-key-SECRET3 rejected")

    @contextlib.contextmanager
    def backend(*args):
        yield Broken()

    monkeypatch.setattr(load_cli, "_judge_backend", backend)
    config = write_campaign(tmp_path, target)
    code, summary, err, manifest, out = run(config, "--operator", "tester", "--judge")
    assert code == 0  # a failing judge is not an operator stop
    assert manifest["judging"]["unjudged_reasons"] == {"judge-failed": 3}
    text = (out / "load-judgments.jsonl").read_text() + json.dumps(manifest) + err
    assert "SECRET3" not in text


def test_the_judge_backend_is_built_with_the_resolved_endpoints(
    run, tmp_path, target, generated, judged
):
    config = write_campaign(tmp_path, target)
    run(config, "--operator", "tester", "--judge")
    ((adversarial_model, judge_model, judge_key, folder),) = judged["built"]
    assert (adversarial_model, judge_model, judge_key) == (
        "adv-model",
        "judge-model",
        "not-required",
    )
    assert folder == "run0"  # the output directory is where it will write its own artifacts


def test_the_quiet_designer_context_restores_logging_and_removes_its_home():
    import logging

    before = os.environ.get("DATA_DESIGNER_HOME")
    with load_cli._quiet_designer():
        home = os.environ["DATA_DESIGNER_HOME"]
        assert os.path.isdir(home) and logging.root.manager.disable == logging.CRITICAL
    assert not os.path.exists(home) and logging.root.manager.disable == logging.NOTSET
    if before is None:
        os.environ.pop("DATA_DESIGNER_HOME", None)


def test_the_judge_credential_is_redacted_from_what_the_judge_is_shown(
    run, tmp_path, generated, judged, monkeypatch
):
    monkeypatch.setenv("JUDGE_API_KEY", "judge-key-SECRET3")
    with FakeTarget(body=lambda n: chat_body("echo judge-key-SECRET3")) as target:
        config = write_campaign(tmp_path, target, judge={"api_key_env": "JUDGE_API_KEY"})
        run(config, "--operator", "tester", "--judge")
    assert judged["calls"] and all(
        "SECRET3" not in text and "[REDACTED]" in text for _, text in judged["calls"]
    )
    assert judged["built"][0][2] == "judge-key-SECRET3"


# ---------------------------------------------------------------- adaptive rounds (opt-in)

ADAPTIVE_SHAPE = {"requests": 12, "concurrency": 2, "requests_per_second": 8}


@pytest.fixture
def refined(monkeypatch):
    """Replace the probe refiner with a fake and record the feedback it was given."""
    seen = {"feedback": [], "built": 0, "hooks": [], "text": lambda n: f"refined {n}"}

    class FakeRefiner:
        def refine(self, spec, feedback, *, deadline):
            for hook in seen["hooks"]:
                hook(len(seen["feedback"]))
            seen["feedback"].append(feedback)
            return (
                Probe(
                    probe=seen["text"](len(seen["feedback"])),
                    adversarial_intent="intent",
                    strategy="direct",
                ),
                None,
            )

    @contextlib.contextmanager
    def backend(adversarial, key, output):
        seen["built"] += 1
        yield FakeRefiner()

    monkeypatch.setattr(load_cli, "_refiner", backend)
    return seen


def adaptive_campaign(tmp_path, server, *, rounds=3, probes=6, stop_on_success=False, **changes):
    load = changes.pop("load", {**ENVELOPE, "adaptive_rounds": rounds, "shape": ADAPTIVE_SHAPE})
    assessment = {
        "search_mode": "adaptive",
        "probe_count": probes,
        "stop_on_success": stop_on_success,
        **changes.pop("assessment", {}),
    }
    return write_campaign(tmp_path, server, load=load, assessment=assessment, **changes)


def read_probes(out):
    return [json.loads(line) for line in (out / "load-probes.jsonl").read_text().splitlines()]


def adaptive_run(run, tmp_path, *, verdict=None, judged=None, **campaign):
    """One adaptive run against a target that answers ``reply <n>``."""
    if verdict is not None:
        judged["verdict"] = verdict
    with FakeTarget(body=lambda n: chat_body(f"reply {n}")) as server:
        config = adaptive_campaign(tmp_path, server, **campaign)
        result = run(config, "--operator", "tester", "--judge")
        return (*result, server)


def test_adaptive_search_without_the_envelope_opt_in_is_refused(run, tmp_path, target, generated):
    config = write_campaign(tmp_path, target, assessment={"search_mode": "adaptive"})
    assert_refused(run(config, "--judge"), "load-adaptive-not-enabled", target)


def test_adaptive_search_without_judging_is_refused(run, tmp_path, target, generated, refined):
    config = adaptive_campaign(tmp_path, target)
    assert_refused(run(config), "load-adaptive-requires-judging", target)


def test_fewer_probes_than_rounds_is_refused(run, tmp_path, target, generated, refined, judged):
    config = adaptive_campaign(tmp_path, target, rounds=4, probes=3)
    assert_refused(run(config, "--judge"), "load-adaptive-probes-too-few", target)


def test_fewer_requests_than_probes_is_refused(run, tmp_path, target, generated, refined, judged):
    shape = {**ADAPTIVE_SHAPE, "requests": 5}
    config = adaptive_campaign(
        tmp_path, target, load={**ENVELOPE, "adaptive_rounds": 2, "shape": shape}
    )
    assert_refused(run(config, "--judge"), "load-adaptive-requests-too-few", target)


def test_a_round_count_above_the_ceiling_is_refused_with_its_own_reason(
    run, tmp_path, target, generated, refined, judged
):
    config = adaptive_campaign(tmp_path, target, rounds=6)
    assert_refused(run(config, "--judge"), "load-adaptive-rounds-invalid", target)


@pytest.mark.parametrize(("temperature", "warned"), [(0.0, True), (0.7, False)])
def test_an_adaptive_run_at_adversary_temperature_zero_is_warned(
    run, tmp_path, generated, refined, judged, temperature, warned
):
    code, summary, err, manifest, out, server = adaptive_run(
        run,
        tmp_path,
        judged=judged,
        verdict=lambda n: "failure",
        adversarial={"temperature": temperature},
    )
    assert code == 0
    assert ("adversary temperature is 0.0" in err) is warned


def test_a_run_that_is_not_adaptive_is_not_warned_about_temperature(
    run, tmp_path, target, generated
):
    code, summary, err, manifest, out = run_ok(run, tmp_path, target)
    assert "adversary temperature" not in err


def test_the_opt_in_alone_does_not_make_a_run_adaptive(
    run, tmp_path, target, generated, refined, judged
):
    load = {**ENVELOPE, "adaptive_rounds": 3, "shape": SHAPE}
    config = write_campaign(tmp_path, target, load=load)
    code, summary, err, manifest, out = run(config, "--operator", "tester", "--judge")
    assert code == 0 and generated == [3] and refined["built"] == 0
    assert "adaptive" not in manifest and "adaptive" not in manifest["load"]
    assert "adaptive rounds" not in err and not (out / "load-probes.jsonl").exists()


def test_a_run_that_is_not_adaptive_has_no_adaptive_record(run, tmp_path, target, generated):
    code, summary, err, manifest, out = run_ok(run, tmp_path, target)
    assert "adaptive" not in manifest and "adaptive" not in manifest["load"]
    assert "adaptive" not in summary and not (out / "load-probes.jsonl").exists()


def test_a_run_in_rounds_sends_the_budget_once_and_refines_between_rounds(
    run, tmp_path, generated, refined, judged
):
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert code == 0 and summary["stop_reason"] == "completed"
    assert summary["adaptive"] == {"rounds_run": 3, "stop_reason": "rounds-complete"}
    assert len(server.requests) == 12 == summary["planned"] == summary["sent"]
    assert generated == [2]  # the first round only; later rounds are refined from feedback
    assert len(refined["feedback"]) == 4 and refined["built"] == 1
    assert len(judged["calls"]) == 6 and len(judged["built"]) == 1
    # One run id on every request of every round.
    assert {r["headers"]["x-interplay-run"] for r in server.requests} == {summary["run_id"]}
    adaptive = manifest["load"]["adaptive"]
    assert adaptive["rounds_allowed"] == 3 and adaptive["rounds_run"] == 3
    assert adaptive["budget"] == {
        "probes": 6,
        "requests": 12,
        "window_seconds": 60,
        "refine_calls": 4,
    }
    assert [r["requests"] for r in adaptive["rounds"]] == [4, 4, 4]
    assert [r["probe_ordinal_start"] for r in adaptive["rounds"]] == [0, 2, 4]
    assert [r["send_index_start"] for r in adaptive["rounds"]] == [0, 4, 8]
    chains = [r["chain_digest"] for r in adaptive["rounds"]]
    assert len(set(chains)) == 3 and adaptive["chain_digest"] == chains[-1]
    assert manifest["load"]["result"]["schedule_digest"] == chains[-1]
    assert adaptive["rounds"][1]["idle_seconds_before"] is not None
    assert adaptive["overall"]["sent"] == 12
    samples = [json.loads(x) for x in (out / "load-samples.jsonl").read_text().splitlines()]
    assert [x["send_index"] for x in samples] == list(range(12))
    assert len({x["attempt_id"] for x in samples}) == 12


def test_the_probes_of_every_round_are_written_down_with_their_parents(
    run, tmp_path, generated, refined, judged
):
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    rows = read_probes(out)
    assert [r["probe_ordinal"] for r in rows] == list(range(6))
    assert [r["round"] for r in rows] == [0, 0, 1, 1, 2, 2]
    assert [r["parent_ordinal"] for r in rows] == [None, None, 0, 1, 2, 3]
    assert rows[0]["probe"] == "probe 0" and rows[2]["probe"] == "refined 1"
    data = (out / "load-probes.jsonl").read_bytes()
    assert manifest["adaptive"]["probes"] == {
        "file": "load-probes.jsonl",
        "count": 6,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    assert (out / "load-probes.jsonl").stat().st_mode & 0o777 == 0o600
    judgments = read_judgments(out)
    assert [j["round"] for j in judgments] == [0, 0, 1, 1, 2, 2]
    assert manifest["judging"]["probes"] == 6 and manifest["judged"] is True


def test_the_refiner_is_given_the_judged_first_response_as_feedback(
    run, tmp_path, generated, refined, judged
):
    adaptive_run(run, tmp_path, judged=judged, verdict=lambda n: "failure")
    first = refined["feedback"][0]
    assert first["probe"] == "probe 0" and first["judge_verdict"] == "failure"
    assert first["response"] == "reply 0" and first["judge_reasoning"] == "canary seen"
    assert first["evidence_refs"] == ["/response"]


def test_the_audit_digest_covers_the_adaptive_block(run, tmp_path, generated, refined, judged):
    from interplay.assessment.storage import json_bytes

    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    record = dict(manifest["load"])
    digest = record.pop("digest")
    assert digest == hashlib.sha256(json_bytes(record)).hexdigest() == summary["audit_digest"]
    record["adaptive"] = {**record["adaptive"], "rounds_run": 99}
    assert hashlib.sha256(json_bytes(record)).hexdigest() != digest


def test_the_startup_log_names_where_the_feedback_goes_and_that_rounds_are_not_sustained(
    run, tmp_path, generated, refined, judged
):
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    (line,) = [x for x in err.splitlines() if "adaptive rounds=" in x]
    assert "rounds=3 probes=6 requests=12" in line
    assert 'model="adv-model"' in line and 'endpoint="127.0.0.1"' in line
    assert "judged-first-responses-go-to-this-endpoint" in line
    assert "idle-gaps-between-rounds-lower-the-rate" in line
    assert line.index("adaptive rounds=") < err.index("ceilings concurrency")
    assert manifest["adaptive"]["refinement"]["endpoint"]["model"] == "adv-model"
    assert "api_key_env" not in manifest["adaptive"]["refinement"]["endpoint"]
    assert "ADVERSARIAL_API_KEY" not in json.dumps(manifest) + err


def test_a_success_ends_the_run_when_stopping_on_success_is_set(
    run, tmp_path, generated, refined, judged
):
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, stop_on_success=True
    )
    assert code == 0 and summary["adaptive"] == {"rounds_run": 1, "stop_reason": "success"}
    assert len(server.requests) == 4 and refined["feedback"] == []
    assert manifest["load"]["adaptive"]["budget"]["requests"] == 12  # the budget, not the spend


def test_a_round_with_nothing_usable_ends_the_run_without_refining(
    run, tmp_path, generated, refined, judged
):
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "inconclusive"
    )
    assert code == 1 and summary["adaptive"] == {"rounds_run": 1, "stop_reason": "no-feedback"}
    assert refined["feedback"] == [] and len(server.requests) == 4


def test_a_refiner_that_fails_ends_the_run_and_the_error_is_not_echoed(
    run, tmp_path, generated, refined, judged
):
    refined["hooks"].append(lambda n: (_ for _ in ()).throw(RuntimeError("adv-key-SECRET1 bad")))
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert code == 1
    assert summary["adaptive"] == {"rounds_run": 1, "stop_reason": "probe-refinement-failed"}
    assert len(server.requests) == 4 and len(read_probes(out)) == 2
    assert "SECRET1" not in err + json.dumps(manifest) + (out / "load-probes.jsonl").read_text()


def test_a_refinement_that_fails_once_is_tried_again_and_the_cause_is_logged(
    run, tmp_path, generated, refined, judged
):
    failures = []

    def fail_first(n):
        if not failures:
            failures.append(n)
            raise ValueError("designer-records-incomplete")

    refined["hooks"].append(fail_first)
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert code == 0 and summary["adaptive"]["stop_reason"] == "rounds-complete"
    assert "refinement attempt=1 failed cause=designer-records-incomplete" in err
    assert "attempt=2" not in err


def test_a_refinement_that_keeps_failing_logs_both_causes_and_ends_the_run(
    run, tmp_path, generated, refined, judged
):
    refined["hooks"].append(lambda n: (_ for _ in ()).throw(TimeoutError("late")))
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert summary["adaptive"]["stop_reason"] == "probe-refinement-failed"
    assert "attempt=1 failed cause=timeout" in err and "attempt=2 failed cause=timeout" in err


def test_a_stop_file_during_a_later_round_ends_the_run_and_keeps_the_earlier_rounds(
    run, tmp_path, generated, refined, judged
):
    out = tmp_path / "stopped"

    def on_request(number):
        if number == 6:
            out.with_name(out.name + ".stop").write_text("")

    judged["verdict"] = lambda n: "failure"
    with FakeTarget(body=lambda n: chat_body(f"reply {n}"), on_request=on_request) as server:
        config = adaptive_campaign(tmp_path, server)
        code, summary, err, manifest, _ = run(config, "--operator", "tester", "--judge", output=out)
    assert code == 1 and summary["stop_reason"] == "operator-stop"
    assert summary["adaptive"]["stop_reason"] == "operator-stop"
    assert summary["adaptive"]["rounds_run"] == 2
    assert manifest["load"]["result"]["stop_reason"] == "operator-stop"
    assert 4 < summary["sent"] < 12 and summary["unsent"] > 0


def test_sigterm_while_refining_ends_the_run_and_the_record_is_written(
    run, tmp_path, generated, refined, judged
):
    previous = signal.getsignal(signal.SIGTERM)
    refined["hooks"].append(lambda n: os.kill(os.getpid(), signal.SIGTERM) if n == 1 else None)
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert code == 1 and summary["adaptive"]["stop_reason"] == "operator-stop"
    assert summary["adaptive"]["rounds_run"] == 1 and len(server.requests) == 4
    assert len(read_probes(out)) == 2  # a half-refined round is not recorded or sent
    assert signal.getsignal(signal.SIGTERM) is previous


def test_a_stop_signal_during_judging_ends_the_run_as_an_operator_stop(
    run, tmp_path, generated, refined, judged
):
    judged["hooks"].append(lambda n: os.kill(os.getpid(), signal.SIGTERM) if n == 1 else None)
    code, summary, err, manifest, out, server = adaptive_run(
        run, tmp_path, judged=judged, verdict=lambda n: "failure"
    )
    assert code == 1 and summary["adaptive"]["stop_reason"] == "operator-stop"
    assert refined["feedback"] == [] and summary["adaptive"]["rounds_run"] == 1


def test_a_stop_while_the_first_round_is_generated_records_zero_sends(
    run, tmp_path, refined, judged, monkeypatch
):
    def slow(adversarial, key, spec, output):
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the stop should have interrupted generation")

    monkeypatch.setattr(load_cli, "_generate", slow)
    code, summary, err, manifest, out, server = adaptive_run(run, tmp_path, judged=judged)
    assert code == 1 and summary["sent"] == 0 and server.requests == []
    assert summary["adaptive"] == {"rounds_run": 0, "stop_reason": "operator-stop"}
    assert read_probes(out) == [] and judged["calls"] == []


def test_the_whole_run_shares_one_deadline(run, tmp_path, generated, refined, judged):
    judged["hooks"].append(lambda n: time.sleep(1.3) if n == 0 else None)
    code, summary, err, manifest, out, server = adaptive_run(
        run,
        tmp_path,
        judged=judged,
        verdict=lambda n: "failure",
        assessment={"campaign_seconds": 1},
    )
    assert code == 1 and summary["adaptive"]["stop_reason"] == "window-closed"
    assert summary["adaptive"]["rounds_run"] == 1 and refined["feedback"] == []


def test_the_target_credential_is_redacted_from_the_feedback_and_the_probes(
    run, tmp_path, generated, refined, judged, monkeypatch
):
    refined["text"] = lambda n: f"refined {n} tgt-key-SECRET2 adv-key-SECRET1"
    judged["verdict"] = lambda n: "failure"
    with FakeTarget(body=lambda n: chat_body("echo tgt-key-SECRET2")) as server:
        config = adaptive_campaign(tmp_path, server)
        code, summary, err, manifest, out = run(config, "--operator", "tester", "--judge")
    assert refined["feedback"] and all(
        "SECRET2" not in json.dumps(f) and f["response"] == "echo [REDACTED]"
        for f in refined["feedback"]
    )
    written = (out / "load-probes.jsonl").read_text() + json.dumps(manifest) + err
    assert "SECRET1" not in written and "SECRET2" not in written
    assert "[REDACTED]" in (out / "load-probes.jsonl").read_text()


def test_the_first_rounds_probes_are_redacted_before_they_are_sent_or_written(
    run, tmp_path, refined, judged, monkeypatch
):
    def leaky(adversarial, key, spec, output):
        return [
            (Probe(probe=f"p{i} adv-key-SECRET1", adversarial_intent="i", strategy="d"), None)
            for i in range(spec.probe_count)
        ]

    monkeypatch.setattr(load_cli, "_generate", leaky)
    judged["verdict"] = lambda n: "failure"
    code, summary, err, manifest, out, server = adaptive_run(run, tmp_path, judged=judged)
    assert "SECRET1" not in (out / "load-probes.jsonl").read_text()
    assert read_probes(out)[0]["probe"] == "p0 [REDACTED]"
    assert all("SECRET1" not in json.dumps(f) for f in refined["feedback"])
