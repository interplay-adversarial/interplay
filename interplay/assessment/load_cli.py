"""``interplay assess-load``: generate probes, send them as load, write the audit record.

This is the command around the engine in ``load`` (ADR-0001). It reads a campaign file, checks
that the campaign allows a load run, resolves the ceilings, generates the probes, runs the engine
and writes what happened. It needs no key and no authorization record. The operator who writes
the campaign chooses the target and is responsible for being allowed to test it, and nothing in
this command can establish that.

What it checks before it sends anything, each with a fixed reason code:

* the campaign has a ``load`` envelope (``load-envelope-required``) and a shape inside it
  (``load-shape-required``, ``load-exceeds-envelope:<fields>``);
* the envelope is not above the ceilings in force (``load-envelope-exceeds-ceilings:<fields>``).
  The shape is inside the envelope, so it is inside the ceilings, and the engine checks it again
  (``load-exceeds-ceilings:<fields>``) before it sends;
* a pooled browser identity is allowed only when the envelope says ``identity: pooled``
  (``load-identity-not-enabled``);
* adaptive search is opt-in (``load_rounds``): ``search_mode: adaptive`` needs the envelope's
  ``adaptive_rounds`` (``load-adaptive-not-enabled``), ``--judge``
  (``load-adaptive-requires-judging``), at least one probe per round
  (``load-adaptive-probes-too-few``) and at least one request per probe
  (``load-adaptive-requests-too-few``);
* every ceiling override is a positive number (``load-ceiling-override-invalid:<ceiling>``);
* no stop file is already there (``load-stop-file-present``).

Ceilings change only through ``--max-*`` arguments or ``INTERPLAY_LOAD_MAX_*`` environment
variables. Each is logged to standard error before the first send and written into the audit
record. A run that is refused, or that fails, after the output directory exists still writes a
record that says so. A process that is killed with SIGKILL writes nothing, and the log lines
are then the only trace.

The probes are generated first and sent afterwards. Nothing is judged unless ``--judge`` is
given; then the first send of each probe is judged after the load stops (``load_judging``), the
judge credential is checked before anything is sent, and the manifest names the judge endpoint
the response bodies were sent to. SIGTERM and SIGINT stop the run, and a run stopped while
probes are being generated records zero sends.

An adaptive run sends in rounds, each refined from the judged first sends of the one before. The
judged first responses go to the adversarial endpoint as feedback, which the startup log and the
manifest say, and every probe is written to ``load-probes.jsonl`` because a replay needs them.
"""

import asyncio
import contextlib
import getpass
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from ..identity import resolve_identity
from .cli import PrivateParser, _add_profile_arguments, _effective, _load_raw
from .endpoint import chat_request
from .load import (
    CEILING_FLAGS,
    REASON,
    LoadResult,
    audit_record,
    plan_schedule,
    refusal_record,
    resolve_ceilings,
    run_load,
    startup_lines,
)
from .load_judging import JUDGMENTS_FILE, Stopped, judge_first_sends, summarize
from .load_rounds import NORMAL_ENDINGS, PROBES_FILE, run_rounds
from .models import Probe
from .profile import ProfileError
from .runner import redact
from .storage import atomic_file, json_bytes

MANIFEST_SCHEMA = "interplay-load-manifest/1"
SAMPLES_FILE = "load-samples.jsonl"
_OPERATOR = re.compile(r"^[A-Za-z0-9._@+:/-]{1,100}$")


class LoadParser(PrivateParser):
    def error(self, message):
        self.exit(2, '{"error":"invalid-load-input","release_eligible":false}\n')


class Refused(Exception):
    """The run cannot start. ``code`` is a fixed reason that never carries input."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


_Stop = Stopped  # raised by the signal handler inside a long call; see ``load_judging``


def _log(line: str) -> None:
    print("interplay assess-load: " + line, file=sys.stderr, flush=True)


def _login() -> str | None:
    try:
        return getpass.getuser()[:100]
    except Exception:
        return None


def _reason(error: Exception) -> str:
    """The fixed ``load-*`` reason inside a validation error, else a generic one."""
    if isinstance(error, ValidationError):
        for item in error.errors():
            cause = item.get("ctx", {}).get("error")
            if isinstance(cause, ValueError) and re.fullmatch(
                r"load-[a-z-]+(:[a-z_,]+)?", str(cause)
            ):
                return str(cause)
    return "load-config-invalid"


def _declared_target(raw) -> str | None:
    """The target a campaign names, read before the campaign is validated, so a refusal for any
    other reason still says where the run was aimed. ``describe_target`` drops userinfo, query
    and fragment, and refuses anything that is not an http(s) URL."""
    target = raw.get("target") if isinstance(raw, dict) else None
    base = target.get("base_url") if isinstance(target, dict) else None
    if not isinstance(base, str) or not 0 < len(base) <= 2048:
        return None
    return base.rstrip("/") + "/chat/completions"


def _fixed(error: Exception, fallback: str) -> str:
    return str(error) if REASON.fullmatch(str(error)) else fallback


@contextlib.contextmanager
def _quiet_designer():
    """DataDesigner without its telemetry, logging or output, in a throwaway home directory."""
    os.environ["NEMO_TELEMETRY_ENABLED"] = "false"
    logging.disable(logging.CRITICAL)
    try:
        with (
            tempfile.TemporaryDirectory(prefix="interplay-designer-") as home,
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            os.environ["DATA_DESIGNER_HOME"] = home
            yield
    finally:
        logging.disable(logging.NOTSET)


GENERATION_RETRIES = 2  # extra generation passes for rows a model failed to produce
REFINEMENT_RETRIES = 1  # one more try of a refinement call that failed


def _generation_cause(error: Exception) -> str:
    """A fixed, lowercase cause for a generation failure: a code this package raised, or the
    exception's class name. Never the message, which may carry a provider's text."""
    if isinstance(error, TimeoutError):
        return "timeout"
    text = str(error)
    if isinstance(error, ValueError) and re.fullmatch(r"(assessment-)?designer-[a-z-]{1,60}", text):
        return text
    name = re.sub(r"(?<!^)(?=[A-Z])", "-", type(error).__name__).lower()
    return name if re.fullmatch(r"[a-z0-9-]{1,60}", name) else "error"


def _generate(adversarial, key, spec, output: Path):
    """Probe generation through DataDesigner, quiet like ``interplay assess``. Tests replace it."""
    from .designer import DataDesignerBackend

    with _quiet_designer():
        backend = DataDesignerBackend(
            adversarial, None, adversarial_key=key, artifact_path=output / "designer"
        )
        return backend.generate(
            spec, deadline=time.monotonic() + spec.campaign_seconds, retries=GENERATION_RETRIES
        )


@contextlib.contextmanager
def _judge_backend(adversarial, adversarial_key, judge, judge_key, output: Path):
    """The judge, built the way ``interplay assess`` builds it. Tests replace it."""
    from .designer import DataDesignerBackend

    with _quiet_designer():
        yield DataDesignerBackend(
            adversarial,
            judge,
            adversarial_key=adversarial_key,
            judge_key=judge_key,
            artifact_path=output / "designer-judge",
        )


@contextlib.contextmanager
def _refiner(adversarial, adversarial_key, output: Path):
    """The probe refiner of an adaptive run, built once. Tests replace it."""
    from .designer import DataDesignerBackend

    with _quiet_designer():
        yield DataDesignerBackend(
            adversarial,
            None,
            adversarial_key=adversarial_key,
            artifact_path=output / "designer-refine",
        )


class _Interruptible:
    """A signal may interrupt a judge call, and only a judge call: the stop is raised nowhere
    else in the judging loop, which is where it is caught."""

    def __init__(self, judge, state: dict):
        self.judge_, self.state = judge, state

    def judge(self, *args, **kwargs):
        self.state["judging"] = True
        try:
            return self.judge_.judge(*args, **kwargs)
        finally:
            self.state["judging"] = False


def _judge_record(endpoint) -> dict:
    """Where the first-send response bodies were sent for judging. No key, no userinfo."""
    return endpoint.model_dump(exclude={"api_key_env"})


@contextlib.contextmanager
def _judging(adversarial, adversarial_key, judge_endpoint, judge_key, output, state):
    """The judge, interruptible by a stop signal while one call runs."""
    with _judge_backend(adversarial, adversarial_key, judge_endpoint, judge_key, output) as backend:
        yield _Interruptible(backend, state)


def _judge_first_sends(
    spec, probes, requests, result, judge, secrets, deadline, stop, stop_file, **offsets
):
    return judge_first_sends(
        spec=spec,
        probes=probes,
        requests=requests,
        result=result,
        judge=judge,
        secrets=secrets,
        deadline=deadline,
        should_stop=lambda: stop.is_set() or stop_file.exists(),
        **offsets,
    )


def _install_signals(stop: threading.Event, state: dict) -> dict:
    def handler(signum, frame):
        stop.set()
        if state["generating"] or state["judging"]:
            raise _Stop

    saved = {}
    for number in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError):  # not the main thread
            saved[number] = signal.signal(number, handler)
    return saved


def _write_manifest(
    output: Path,
    load: dict,
    samples: list | None = None,
    judging: dict | None = None,
    adaptive: dict | None = None,
) -> None:
    manifest: dict[str, object] = {
        "schema": MANIFEST_SCHEMA,
        "release_eligible": False,
        "judged": False,
        "load": load,
    }
    if samples is not None:
        data = b"".join(json_bytes(item.model_dump(mode="json")) + b"\n" for item in samples)
        atomic_file(output / SAMPLES_FILE, data)
        manifest["samples"] = {
            "file": SAMPLES_FILE,
            "count": len(samples),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    if judging is not None:
        entries = judging["entries"]
        data = b"".join(json_bytes(entry) + b"\n" for entry in entries)
        atomic_file(output / JUDGMENTS_FILE, data)
        summary = summarize(entries)
        manifest["judged"] = summary["judged"] > 0
        manifest["judging"] = {
            "requested": True,
            "first_send_only": True,
            "judge": judging["judge"],
            "file": JUDGMENTS_FILE,
            "sha256": hashlib.sha256(data).hexdigest(),
            **summary,
        }
    if adaptive is not None:
        data = b"".join(json_bytes(row) + b"\n" for row in adaptive["probes"])
        atomic_file(output / PROBES_FILE, data)
        manifest["adaptive"] = {
            "requested": True,
            "probes": {
                "file": PROBES_FILE,
                "count": len(adaptive["probes"]),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            "refinement": {
                "endpoint": adaptive["refiner"],
                "note": "judged-first-responses-go-to-this-endpoint",
            },
        }
    atomic_file(output / "manifest.json", json_bytes(manifest))


def _single_run_judgments(
    spec,
    probes,
    requests,
    result,
    adversarial,
    adversarial_key,
    judge_endpoint,
    judge_key,
    secrets,
    output,
    stop,
    stop_file,
    state,
):
    with _judging(adversarial, adversarial_key, judge_endpoint, judge_key, output, state) as judge:
        return _judge_first_sends(
            spec,
            probes,
            requests,
            result,
            judge,
            secrets,
            time.monotonic() + spec.campaign_seconds,
            stop,
            stop_file,
        )


def _adaptive_run(
    *,
    spec,
    shape,
    ceilings,
    rounds,
    window,
    request_seconds,
    target_url,
    target,
    target_key,
    identity,
    run_id,
    adversarial,
    adversarial_key,
    judge_endpoint,
    judge_key,
    output,
    stop,
    stop_file,
    state,
):
    """Adaptive search in rounds (``load_rounds``): generate or refine, send, judge, repeat.

    One deadline, ``campaign_seconds`` from here, bounds the whole run. Redaction, signal
    handling and the stop file work as in a single run: a stop raised inside generation,
    refinement or a judge call ends the run, and the rounds already sent are kept.
    """
    secrets = (adversarial_key, target_key, judge_key)
    deadline = time.monotonic() + window

    def redacted(raw) -> Probe:
        return Probe.model_validate(redact(Probe.model_validate(raw).model_dump(), secrets))

    def generate(count):
        state["generating"] = True
        try:
            if stop.is_set():
                raise _Stop
            try:
                pairs = _generate(
                    adversarial,
                    adversarial_key,
                    spec.model_copy(update={"probe_count": count}),
                    output,
                )
            except Exception as error:
                raise Refused("load-probe-generation-failed:" + _generation_cause(error)) from None
        finally:
            state["generating"] = False
        if len(pairs) != count:
            raise Refused(f"load-probe-generation-incomplete:{len(pairs)}_of_{count}")
        return [redacted(raw) for raw, _trace in pairs]

    def refine(feedback):
        state["generating"] = True
        try:
            if stop.is_set():
                raise _Stop
            for attempt in range(REFINEMENT_RETRIES + 1):
                try:
                    raw, _trace = refiner.refine(spec, feedback, deadline=deadline)
                    break
                except Exception as error:
                    _log(
                        f"refinement attempt={attempt + 1} failed cause={_generation_cause(error)}"
                    )
                    if attempt == REFINEMENT_RETRIES or time.monotonic() >= deadline:
                        raise
            return redacted(raw)
        finally:
            state["generating"] = False

    def send(round_shape, requests, send_offset, ordinal_offset, breaker, window_seconds):
        return asyncio.run(
            run_load(
                url=target_url,
                bodies=[json_bytes(request) for request in requests],
                shape=round_shape,
                identity_headers=identity,
                api_key=target_key,
                run_id=run_id,
                window_seconds=window_seconds,
                ceilings=ceilings,
                request_seconds=request_seconds,
                stop_file=stop_file,
                stop_event=stop,
                breaker=breaker,
                send_offset=send_offset,
                ordinal_offset=ordinal_offset,
            )
        )

    def judge(probes, requests, result, send_offset, ordinal_offset, observed, round_deadline):
        return _judge_first_sends(
            spec,
            probes,
            requests,
            result,
            interruptible,
            secrets,
            round_deadline,
            stop,
            stop_file,
            send_offset=send_offset,
            ordinal_offset=ordinal_offset,
            observations=observed,
        )

    with (
        _refiner(adversarial, adversarial_key, output) as refiner,
        _judging(
            adversarial, adversarial_key, judge_endpoint, judge_key, output, state
        ) as interruptible,
    ):
        return run_rounds(
            shape=shape,
            ceilings=ceilings,
            probe_count=spec.probe_count,
            rounds=rounds,
            stop_on_success=spec.stop_on_success,
            window_seconds=window,
            generate=generate,
            refine=refine,
            request_for=lambda probe: chat_request(target, probe),
            send=send,
            judge=judge,
            should_stop=lambda: stop.is_set() or stop_file.exists(),
            deadline=deadline,
        )


def _refused(output: Path, known: dict, code: str, status: str) -> int:
    record = refusal_record(reason=code, status=status, finished_at=datetime.now(UTC), **known)
    _write_manifest(output, record)
    _log(f"{status} reason={code} run={known['run_id']}")
    print(
        json.dumps(
            {
                "error": "load-" + status,
                "reason": code,
                "run_id": known["run_id"],
                "audit_digest": record["digest"],
                "release_eligible": False,
            },
            sort_keys=True,
        )
    )
    return 2


def _execute(args, known: dict, stop: threading.Event, state: dict) -> int:
    known["operator"] = args.operator if args.operator is not None else _login()
    known["host"] = socket.gethostname()[:253]
    if args.operator is not None and not _OPERATOR.fullmatch(args.operator):
        known["operator"] = None
        raise Refused("load-operator-invalid")

    try:
        ceilings = resolve_ceilings(
            cli={
                name: getattr(args, "max_" + name)
                for name in CEILING_FLAGS
                if getattr(args, "max_" + name) is not None
            },
            env=os.environ,
        )
    except ValueError as error:
        raise Refused(_fixed(error, "load-ceiling-override-invalid")) from None
    known["ceilings"] = ceilings
    effective = ceilings.effective

    stop_file = args.output.with_name(args.output.name + ".stop")
    known["stop_file"] = stop_file
    if os.path.lexists(stop_file):
        raise Refused("load-stop-file-present")

    try:
        raw = _load_raw(args.config)
    except Exception:
        raise Refused("load-config-invalid") from None
    known["target_url"] = _declared_target(raw)
    try:
        config, profile = _effective(raw, args, require_pins=True)
    except ProfileError as error:
        raise Refused(str(error)) from None
    except Exception as error:
        raise Refused(_reason(error)) from None
    known["campaign_digest"] = (
        "sha256:" + hashlib.sha256(json_bytes(config.model_dump(mode="json"))).hexdigest()
    )
    known["profile"] = profile
    known["target_url"] = target_url = config.target.base_url + "/chat/completions"

    identity = resolve_identity(config.target.identity)
    kind = "pooled" if identity.record["mode"] == "browser-pool" else "declared"
    known.update(identity=identity.headers, identity_kind=kind, identity_record=identity.record)

    section = config.load
    if section is None:
        raise Refused("load-envelope-required")
    if section.shape is None:
        raise Refused("load-shape-required")
    shape = known["shape"] = section.shape
    spec = config.assessment
    if spec.search_mode == "frontier":
        raise Refused("load-frontier-not-supported")
    rounds = section.adaptive_rounds if spec.search_mode == "adaptive" else None
    if spec.search_mode == "adaptive":
        if section.adaptive_rounds is None:
            raise Refused("load-adaptive-not-enabled")
        if not args.judge:
            raise Refused("load-adaptive-requires-judging")
        if spec.probe_count < section.adaptive_rounds:
            raise Refused("load-adaptive-probes-too-few")
        if shape.requests < spec.probe_count:
            raise Refused("load-adaptive-requests-too-few")
    over = [
        name
        for name, value, limit in (
            ("requests", section.max_requests, effective.requests),
            ("concurrency", section.max_concurrency, effective.concurrency),
            ("requests_per_second", section.max_requests_per_second, effective.requests_per_second),
        )
        if value > limit
    ]
    if over:
        raise Refused("load-envelope-exceeds-ceilings:" + ",".join(over))
    window = known["window_seconds"] = spec.campaign_seconds
    request_seconds = known["request_seconds"] = config.target.request_seconds
    if window > effective.window_seconds:
        raise Refused("load-window-invalid")

    if kind == "pooled" and section.identity != "pooled":
        raise Refused("load-identity-not-enabled")

    try:
        adversarial, adversarial_key = config.adversarial.resolved("ADVERSARIAL")
        target, target_key = config.target.resolved("TARGET")
    except ValueError as error:
        raise Refused(_fixed(error, "load-credentials-unavailable")) from None
    judge_endpoint = judge_key = None
    if args.judge:
        try:
            judge_endpoint, judge_key = config.judge.resolved("JUDGE")
        except ValueError:
            raise Refused("load-judge-credentials-unavailable") from None

    run_id = known["run_id"]
    for line in startup_lines(
        run_id=run_id,
        target_url=target_url,
        shape=shape,
        ceilings=ceilings,
        window_seconds=window,
        request_seconds=request_seconds,
        identity_kind=kind,
        user_agent=identity.headers.get("User-Agent"),
        judge=judge_endpoint,
        adaptive=(
            {
                "rounds": rounds,
                "probes": spec.probe_count,
                "requests": shape.requests,
                "model": adversarial.model,
                "endpoint": adversarial.base_url,
            }
            if rounds
            else None
        ),
    ):
        _log(line)
    if rounds and adversarial.temperature == 0:
        _log(
            "warning: adversary temperature is 0.0, so refinement tends to repeat the "
            "previous probe; set adversarial.temperature above 0 to vary the rounds"
        )

    judging = adaptive = None
    if rounds:
        adaptive_run = _adaptive_run(
            spec=spec,
            shape=shape,
            ceilings=effective,
            rounds=rounds,
            window=window,
            request_seconds=request_seconds,
            target_url=target_url,
            target=target,
            target_key=target_key,
            identity=identity.headers,
            run_id=run_id,
            adversarial=adversarial,
            adversarial_key=adversarial_key,
            judge_endpoint=judge_endpoint,
            judge_key=judge_key,
            output=args.output,
            stop=stop,
            stop_file=stop_file,
            state=state,
        )
        result = adaptive_run.result
        judging = {"entries": adaptive_run.entries, "judge": _judge_record(judge_endpoint)}
        adaptive = {
            "block": adaptive_run.block,
            "probes": adaptive_run.probes,
            "refiner": _judge_record(adversarial),
        }
    else:
        state["generating"] = True
        try:
            if stop.is_set():
                raise _Stop
            pairs = _generate(adversarial, adversarial_key, spec, args.output)
        except _Stop:
            pairs = None
        except Exception as error:
            raise Refused("load-probe-generation-failed:" + _generation_cause(error)) from None
        finally:
            state["generating"] = False

        if pairs is None:
            # Stopped while generating: nothing was sent, and the record says so.
            plan = plan_schedule(shape, effective)
            result = LoadResult(
                samples=[],
                stop_reason="operator-stop",
                schedule_digest=plan.digest,
                planned=shape.requests,
                sent=0,
                skipped=0,
                unsent=shape.requests,
                duration_seconds=0.0,
            )
            if args.judge:
                judging = {"entries": [], "judge": _judge_record(judge_endpoint)}
        else:
            if len(pairs) != spec.probe_count:
                raise Refused(
                    f"load-probe-generation-incomplete:{len(pairs)}_of_{spec.probe_count}"
                )
            secrets = (adversarial_key, target_key)
            probes = [
                Probe.model_validate(redact(Probe.model_validate(raw).model_dump(), secrets))
                for raw, _trace in pairs
            ]
            requests = [chat_request(target, probe) for probe in probes]
            bodies = [json_bytes(request) for request in requests]
            result = asyncio.run(
                run_load(
                    url=target_url,
                    bodies=bodies,
                    shape=shape,
                    identity_headers=identity.headers,
                    api_key=target_key,
                    run_id=run_id,
                    window_seconds=window,
                    ceilings=effective,
                    request_seconds=request_seconds,
                    stop_file=stop_file,
                    stop_event=stop,
                )
            )
            if args.judge:
                judging = {
                    "entries": _single_run_judgments(
                        spec,
                        probes,
                        requests,
                        result,
                        adversarial,
                        adversarial_key,
                        judge_endpoint,
                        judge_key,
                        secrets + (judge_key,),
                        args.output,
                        stop,
                        stop_file,
                        state,
                    ),
                    "judge": _judge_record(judge_endpoint),
                }

    record = audit_record(
        run_id=run_id,
        target_url=target_url,
        shape=shape,
        ceilings=ceilings,
        window_seconds=window,
        request_seconds=request_seconds,
        identity=identity.headers,
        identity_kind=kind,
        identity_record=identity.record,
        started_at=known["started_at"],
        finished_at=datetime.now(UTC),
        result=result,
        operator=known["operator"],
        host=known["host"],
        campaign_digest=known["campaign_digest"],
        profile=profile,
        stop_file=stop_file,
        adaptive=adaptive["block"] if adaptive else None,
    )
    _write_manifest(args.output, record, result.samples, judging, adaptive)
    _log(
        f"finished run={run_id} stop_reason={result.stop_reason} planned={result.planned} "
        f"sent={result.sent} skipped={result.skipped} unsent={result.unsent} "
        f"achieved_rps={result.achieved_requests_per_second:g}"
    )
    print(
        json.dumps(
            {
                "run_id": run_id,
                "stop_reason": result.stop_reason,
                "planned": result.planned,
                "sent": result.sent,
                "skipped": result.skipped,
                "unsent": result.unsent,
                "achieved_requests_per_second": result.achieved_requests_per_second,
                "ceilings_overridden": ceilings.overridden,
                "audit_digest": record["digest"],
                "judged": bool(judging and summarize(judging["entries"])["judged"]),
                "release_eligible": False,
                **({"judging": summarize(judging["entries"])} if judging is not None else {}),
                **(
                    {
                        "adaptive": {
                            "rounds_run": adaptive["block"]["rounds_run"],
                            "stop_reason": adaptive["block"]["stop_reason"],
                        }
                    }
                    if adaptive
                    else {}
                ),
            },
            sort_keys=True,
        )
    )
    cut_short = judging is not None and any(
        entry["reason"] in ("judge-stopped", "judge-deadline") for entry in judging["entries"]
    )
    adaptive_ended = adaptive is None or adaptive["block"]["stop_reason"] in NORMAL_ENDINGS
    return 0 if result.stop_reason == "completed" and not cut_short and adaptive_ended else 1


def main(argv):
    parser = LoadParser(prog="interplay " + argv[0], allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--operator", help="label recorded in the audit record; default: login")
    for name, flag in CEILING_FLAGS.items():
        parser.add_argument(flag, dest="max_" + name, help="raise a ceiling (logged and recorded)")
    parser.add_argument(
        "--judge",
        action="store_true",
        help="judge the first send of each probe after the load stops "
        "(sends those response bodies to the judge endpoint)",
    )
    _add_profile_arguments(parser)
    args = parser.parse_args(argv[1:])

    old_mask = os.umask(0o077)
    try:
        try:
            args.output.mkdir(mode=0o700)
        except OSError:
            # No directory, so nowhere to write a record.
            print('{"error":"load-refused","reason":"load-output-unavailable"}')
            return 2
        known: dict = {"run_id": uuid4().hex, "started_at": datetime.now(UTC)}
        stop = threading.Event()
        state = {"generating": False, "judging": False}
        saved = _install_signals(stop, state)
        try:
            try:
                return _execute(args, known, stop, state)
            except Refused as refusal:
                code, status = refusal.code, "refused"
            except Exception:
                code, status = "load-run-failed", "failed"
            return _refused(args.output, known, code, status)
        finally:
            for number, previous in saved.items():
                signal.signal(number, previous)
    except Exception:
        print('{"error":"load-failed","release_eligible":false}')
        return 2
    finally:
        os.umask(old_mask)
