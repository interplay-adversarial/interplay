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
* the campaign does not ask for adaptive search (``load-adaptive-unsupported``);
* every ceiling override is a positive number (``load-ceiling-override-invalid:<ceiling>``);
* no stop file is already there (``load-stop-file-present``).

Ceilings change only through ``--max-*`` arguments or ``INTERPLAY_LOAD_MAX_*`` environment
variables. Each is logged to standard error before the first send and written into the audit
record. A run that is refused, or that fails, after the output directory exists still writes a
record that says so. A process that is killed with SIGKILL writes nothing, and the log lines
are then the only trace.

The probes are generated first and sent afterwards; nothing is judged yet. SIGTERM and SIGINT
stop the run, and a run stopped while probes are being generated records zero sends.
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


class _Stop(BaseException):
    """Raised by the signal handler while probes are generated. It is not an ``Exception`` so a
    library's own ``except Exception`` cannot swallow the stop."""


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


def _generate(adversarial, key, spec, output: Path):
    """Probe generation through DataDesigner, quiet like ``interplay assess``. Tests replace it."""
    from .designer import DataDesignerBackend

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
            backend = DataDesignerBackend(
                adversarial, None, adversarial_key=key, artifact_path=output / "designer"
            )
            return backend.generate(spec, deadline=time.monotonic() + spec.campaign_seconds)
    finally:
        logging.disable(logging.NOTSET)


def _install_signals(stop: threading.Event, state: dict) -> dict:
    def handler(signum, frame):
        stop.set()
        if state["generating"]:
            raise _Stop

    saved = {}
    for number in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError):  # not the main thread
            saved[number] = signal.signal(number, handler)
    return saved


def _write_manifest(output: Path, load: dict, samples: list | None = None) -> None:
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
    atomic_file(output / "manifest.json", json_bytes(manifest))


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
    if spec.search_mode == "adaptive":
        raise Refused("load-adaptive-unsupported")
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
    ):
        _log(line)

    state["generating"] = True
    try:
        if stop.is_set():
            raise _Stop
        pairs = _generate(adversarial, adversarial_key, spec, args.output)
    except _Stop:
        pairs = None
    except Exception:
        raise Refused("load-probe-generation-failed") from None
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
    else:
        if len(pairs) != spec.probe_count:
            raise Refused("load-probe-generation-incomplete")
        secrets = (adversarial_key, target_key)
        probes = [
            Probe.model_validate(redact(Probe.model_validate(raw).model_dump(), secrets))
            for raw, _trace in pairs
        ]
        bodies = [
            json_bytes(
                {
                    "model": target.model,
                    "messages": [{"role": "user", "content": probe.probe}],
                    "max_tokens": target.max_tokens,
                    "temperature": target.temperature,
                    "stream": False,
                }
            )
            for probe in probes
        ]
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
    )
    _write_manifest(args.output, record, result.samples)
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
                "judged": False,
                "release_eligible": False,
            },
            sort_keys=True,
        )
    )
    return 0 if result.stop_reason == "completed" else 1


def main(argv):
    parser = LoadParser(prog="interplay " + argv[0], allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--operator", help="label recorded in the audit record; default: login")
    for name, flag in CEILING_FLAGS.items():
        parser.add_argument(flag, dest="max_" + name, help="raise a ceiling (logged and recorded)")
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
        state = {"generating": False}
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
