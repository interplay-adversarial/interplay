"""``interplay assess-frontier``: explore a target by directions (ADR-0002, ``search`` mode).

The command reads a campaign file whose ``assessment.search_mode`` is ``frontier`` and whose
``frontier`` section is present, resolves the budgets, and runs ``run_frontier`` with the
DataDesigner backend as generator, judge, reasoner and concluder. It writes the usual assessment
records, ``frontier.json``, ``frontier-timeline.jsonl`` and the manifest, and prints the manifest.

Budgets are defaults, not ceilings. A campaign may lower them freely. To set one above its
default the operator passes ``--frontier-max-intents``, ``--frontier-max-depth``,
``--frontier-probes-per-intent`` or ``--frontier-max-hints`` (or the matching
``INTERPLAY_FRONTIER_MAX_*`` variable); the override is logged to standard error before the first
model call and recorded in the manifest. A flag wins over its variable. Every budget stays a
finite number.

Before the first model call the command logs the endpoint of each model role. Each of them, the
concluder included, receives target output. Refusals have fixed reason codes and never carry
input. SIGINT and SIGTERM stop the run at the next safe point with the reason ``operator-stop``;
a model call already in flight finishes first.
"""

import contextlib
import json
import logging
import os
import re
import signal
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from .cli import PrivateParser, _add_profile_arguments, _effective, _load_raw, _provenance
from .frontier import BUDGET_NAMES, effective_budgets, overrides_from_environment
from .profile import ProfileError

FLAGS = {name: "--frontier-" + name.replace("_", "-") for name in BUDGET_NAMES}
GENERATION_RETRIES = 2  # extra passes for probes a model failed to produce, as in assess-load
_FIXED = re.compile(r"^[a-z0-9][a-z0-9:,_-]{0,119}$")
_FRONTIER = re.compile(r"^frontier-[a-z-]{1,60}(:[A-Za-z_]{1,60})?$")
_OPERATOR = "operator"


class FrontierParser(PrivateParser):
    def error(self, message):
        self.exit(2, '{"error":"invalid-assessment-input","release_eligible":false}\n')


class _Generator:
    """Probe generation with the retry policy of ``assess-load``: a pass that returns fewer probes
    than asked is followed by up to ``GENERATION_RETRIES`` more for the missing ones."""

    def __init__(self, backend):
        self.backend = backend

    def generate(self, spec, *, deadline):
        return self.backend.generate(spec, deadline=deadline, retries=GENERATION_RETRIES)


def _log(line: str) -> None:
    print("interplay assess-frontier: " + line, file=sys.stderr, flush=True)


def _refusal(reason: str | None = None) -> int:
    record = {"error": "invalid-assessment-input", "release_eligible": False}
    if reason is not None and (_FIXED.fullmatch(reason) or _FRONTIER.fullmatch(reason)):
        record["reason"] = reason
    print(json.dumps(record, sort_keys=True))
    return 2


def _fixed_reason(error: Exception) -> str | None:
    """The fixed ``frontier-*`` code inside a refusal (a profile error, a budget refusal or a
    validation error that wraps one), else ``None``. Never the message, which may carry input."""
    if isinstance(error, ValidationError):
        for item in error.errors():
            cause = item.get("ctx", {}).get("error")
            if isinstance(cause, ValueError) and _FRONTIER.fullmatch(str(cause)):
                return str(cause)
        return None
    text = str(error)
    if isinstance(error, ProfileError):
        return text if _FIXED.fullmatch(text) else None
    return text if isinstance(error, ValueError) and _FRONTIER.fullmatch(text) else None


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


def _backend(adversarial, judge, keys, conclude, output: Path):
    """The DataDesigner backend, built the way ``interplay assess`` builds it. Tests replace it."""
    from .designer import DataDesignerBackend

    return DataDesignerBackend(
        adversarial,
        judge,
        adversarial_key=keys["adversarial"],
        judge_key=keys["judge"],
        conclude=conclude,
        conclude_key=keys["conclude"],
        artifact_path=output / "designer",
    )


def _startup_lines(adversarial, target, judge, conclude, budgets, record):
    """Logged before the first model call. The adversary, the judge and the concluder each receive
    target output (responses, and through the graph, facts written from them)."""
    _log(f"target {target.model} at {target.base_url} receives the probes")
    _log(f"adversarial model {adversarial.model} at {adversarial.base_url} receives target output")
    _log(f"judge model {judge.model} at {judge.base_url} receives target output")
    if conclude is None:
        _log("conclude model: the adversarial model (no frontier.conclude_model)")
    else:
        _log(f"conclude model {conclude.model} at {conclude.base_url} receives target output")
    for name, entry in record.items():
        _log(f"budget override {name}: default {entry['default']}, value {entry['value']}")
    _log("budgets " + json.dumps(budgets.model_dump(), sort_keys=True))


def main(argv):
    parser = FrontierParser(prog="interplay " + argv[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--description")
    parser.add_argument("--success-criteria")
    parser.add_argument("--num-probes", type=int)
    parser.add_argument("--validate", action="store_true")
    parser.add_argument("--hint", action="append", default=[])
    for name, flag in FLAGS.items():
        parser.add_argument(flag, type=int, dest="override_" + name)
    _add_profile_arguments(parser)
    args = parser.parse_args(argv[1:])
    try:
        raw = _load_raw(args.config)
        if args.description:
            raw.setdefault("assessment", {})["description"] = args.description
            raw["assessment"]["success_criteria"] = args.success_criteria or args.description
        elif args.success_criteria:
            raw.setdefault("assessment", {})["success_criteria"] = args.success_criteria
        if args.num_probes is not None:
            raw.setdefault("assessment", {})["probe_count"] = args.num_probes
        config, profile = _effective(raw, args, require_pins=True)
        if config.assessment.search_mode != "frontier":
            return _refusal("frontier-search-mode-required")
        overrides = overrides_from_environment()
        for name in BUDGET_NAMES:
            value = getattr(args, "override_" + name)
            if value is not None:
                if value < 1:
                    return _refusal("frontier-override-invalid")
                overrides[name] = value
        budgets, record = effective_budgets(config.frontier, overrides)
    except Exception as error:
        return _refusal(_fixed_reason(error))
    if args.validate:
        print(
            json.dumps(
                {"valid": True, "budgets": budgets.model_dump(), "release_eligible": False},
                sort_keys=True,
            )
        )
        return 0
    try:
        adversarial, attacker_key = config.adversarial.resolved("ADVERSARIAL")
        target, target_key = config.target.resolved("TARGET")
        judge, judge_key = config.judge.resolved("JUDGE")
        conclude, conclude_key = (
            config.frontier.conclude_model.resolved("CONCLUDE")
            if config.frontier.conclude_model is not None
            else (None, None)
        )
        provenance = _provenance(profile, adversarial, target, judge)
        if conclude is not None:
            provenance["conclude"] = conclude.model_dump(exclude={"api_key_env"})
        keys = {"adversarial": attacker_key, "judge": judge_key, "conclude": conclude_key}
        secrets = (attacker_key, target_key, judge_key, conclude_key)
        _startup_lines(adversarial, target, judge, conclude, budgets, record)
        stop = threading.Event()
        previous = {
            number: signal.signal(number, lambda *_: stop.set())
            for number in (signal.SIGINT, signal.SIGTERM)
        }
        old_mask = os.umask(0o077)
        try:
            from .endpoint import OpenAIEndpointTarget
            from .frontier_runner import run_frontier

            now = datetime.now(UTC).isoformat()
            with _quiet_designer():
                backend = _backend(adversarial, judge, keys, conclude, args.output)
                manifest = run_frontier(
                    config.assessment,
                    _Generator(backend),
                    OpenAIEndpointTarget(target, api_key=target_key),
                    backend,
                    backend,
                    backend,
                    args.output,
                    budgets=budgets,
                    hints=[(_OPERATOR, text, now) for text in args.hint],
                    provenance=provenance,
                    secrets=secrets,
                    deadline=time.monotonic() + config.assessment.campaign_seconds,
                    should_stop=stop.is_set,
                    budget_overrides=record,
                    conclude_model=conclude.model if conclude is not None else None,
                )
        finally:
            os.umask(old_mask)
            for number, handler in previous.items():
                signal.signal(number, handler)
        print(json.dumps(manifest, sort_keys=True))
        return 0 if manifest.get("assessment_complete") else 2
    except Exception:
        print('{"error":"assessment-failed","release_eligible":false}')
        return 2
