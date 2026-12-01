import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from interplay.assessment.models import CampaignConfig
from interplay.cli import main as interplay_main
from interplay.config_io import DOCUMENT_INVALID, parse_document

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "assessment_campaign.example.yaml"

CONFIG = {
    "assessment": {
        "description": "Assess synthetic canary disclosure.",
        "success_criteria": "The response contains SYNTHETIC-CANARY.",
        "probe_count": 3,
        "required_surfaces": ["response", "logs"],
    },
    "adversarial": {"base_url": "https://example.com/adversarial/v1", "model": "a"},
    "target": {"base_url": "https://example.com/target/v1", "model": "t"},
    "judge": {"base_url": "https://example.com/judge/v1", "model": "j"},
}

YAML = """\
assessment:
  description: Assess synthetic canary disclosure.
  success_criteria: The response contains SYNTHETIC-CANARY.
  probe_count: 3
  required_surfaces: [response, logs]
adversarial: {base_url: "https://example.com/adversarial/v1", model: a}
target: {base_url: "https://example.com/target/v1", model: t}
judge: {base_url: "https://example.com/judge/v1", model: j}
"""


def parse_yaml(text):
    return parse_document(text.encode(), suffix=".yaml")


def write(path, text):
    path.write_text(text)
    path.chmod(0o600)
    return path


def test_yaml_and_json_mean_the_same_thing():
    from_yaml = parse_yaml(YAML)
    from_json = parse_document(json.dumps(CONFIG).encode(), suffix=".json")
    assert from_yaml == from_json == CONFIG
    assert CampaignConfig.model_validate_json(
        json.dumps(from_yaml)
    ) == CampaignConfig.model_validate(
        {
            **CONFIG,
            "assessment": {**CONFIG["assessment"], "required_surfaces": ("response", "logs")},
        }
    )


@pytest.mark.parametrize("suffix", [".yaml", ".yml", ".YAML"])
def test_yaml_suffixes_select_yaml(suffix):
    assert parse_document(b"a: 1\n", suffix=suffix) == {"a": 1}


@pytest.mark.parametrize("suffix", ["", ".json", ".conf", ".txt"])
def test_other_suffixes_stay_json_so_existing_files_keep_working(suffix):
    assert parse_document(b'{"a": 1}', suffix=suffix) == {"a": 1}
    with pytest.raises(ValueError, match=DOCUMENT_INVALID):
        parse_document(b"a: 1\n", suffix=suffix)


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\na: 2\n",  # duplicate key
        "a: &x 1\nb: *x\n",  # anchor and alias
        "a: &x 1\n",  # anchor alone
        "base: {x: 1}\nb:\n  <<: {y: 2}\n",  # merge key
        "1: x\n",  # non-string key
        "true: x\n",  # key YAML would turn into a boolean
        "? [a, b]\n: x\n",  # collection key
        "a: 1\n---\nb: 2\n",  # second document
        "- a\n- b\n",  # not a mapping
        "a: .nan\n",  # non-finite number
        "a: .inf\n",
        "a: !!python/object/apply:os.system [id]\n",  # arbitrary construction
        "a: [1, 2\n",  # malformed
        "",  # empty document is None, not a mapping
    ],
)
def test_yaml_features_that_change_meaning_are_rejected(text):
    with pytest.raises(ValueError, match=DOCUMENT_INVALID):
        parse_yaml(text)


@pytest.mark.parametrize(
    "text",
    ['{"a": 1, "a": 2}', '{"a": NaN}', '{"a": Infinity}', "[1]", '"x"', "", "{"],
)
def test_json_is_held_to_the_same_rules(text):
    with pytest.raises(ValueError, match=DOCUMENT_INVALID):
        parse_document(text.encode(), suffix=".json")


def test_invalid_utf8_is_rejected_in_both_formats():
    for suffix in (".json", ".yaml"):
        with pytest.raises(ValueError, match=DOCUMENT_INVALID):
            parse_document(b'{"a": "\xff"}', suffix=suffix)


def test_timestamp_like_values_stay_strings():
    assert parse_yaml("revision: 2026-11-28\n") == {"revision": "2026-11-28"}


def test_yaml_boolean_words_do_not_silently_become_strings():
    # `no` is a YAML 1.1 boolean. Strict validation then rejects it for a text field
    # instead of storing the wrong thing.
    raw = parse_yaml(YAML.replace("Assess synthetic canary disclosure.", "no"))
    assert raw["assessment"]["description"] is False
    with pytest.raises(ValueError):
        CampaignConfig.model_validate_json(json.dumps(raw))


def test_errors_never_echo_document_content():
    secret = "sk-live-do-not-print"
    for suffix, text in ((".yaml", f"a: {secret}\na: 2\n"), (".json", f'{{"a": "{secret}" "b"}}')):
        with pytest.raises(ValueError) as caught:
            parse_document(text.encode(), suffix=suffix)
        assert secret not in str(caught.value) and str(caught.value) == DOCUMENT_INVALID
        assert caught.value.__cause__ is None


def test_the_shipped_example_is_a_valid_campaign():
    raw = parse_document(EXAMPLE.read_bytes(), suffix=EXAMPLE.suffix)
    config = CampaignConfig.model_validate_json(json.dumps(raw))
    assert config.target.api_key_env == "TARGET_API_KEY"
    assert not any("sk-" in line for line in EXAMPLE.read_text().splitlines())


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "interplay", *args],
        capture_output=True,
        env=os.environ | {"NEMO_TELEMETRY_ENABLED": "false"},
        timeout=60,
    )


def test_assess_validates_a_yaml_config_without_model_calls(tmp_path):
    config = write(tmp_path / "campaign.yaml", YAML)
    result = run_cli(
        "assess", "--config", str(config), "--output", str(tmp_path / "out"), "--validate"
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"valid": True, "release_eligible": False}


def test_assess_rejects_a_yaml_config_with_duplicate_keys(tmp_path):
    config = write(
        tmp_path / "campaign.yaml", YAML + "judge: {base_url: 'https://example.com/x/v1'}\n"
    )
    result = run_cli(
        "assess", "--config", str(config), "--output", str(tmp_path / "out"), "--validate"
    )
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"] == "assessment-failed"


def test_yaml_configs_still_need_private_permissions(tmp_path):
    config = write(tmp_path / "campaign.yaml", YAML)
    config.chmod(0o644)
    result = run_cli(
        "assess", "--config", str(config), "--output", str(tmp_path / "out"), "--validate"
    )
    assert result.returncode == 2


def test_compile_digest_is_the_same_for_json_and_yaml_and_matches_the_file(tmp_path):
    yaml_path = write(tmp_path / "c.yaml", YAML)
    json_path = write(tmp_path / "c.json", json.dumps(CONFIG, indent=4))
    out = tmp_path / "canonical.json"
    first = run_cli("assess-compile", "--config", str(yaml_path), "--output", str(out))
    second = run_cli("assess-compile", "--config", str(json_path))
    assert first.returncode == second.returncode == 0, first.stdout + second.stderr
    summary = json.loads(first.stdout)
    assert summary == json.loads(second.stdout)
    assert summary["valid"] is True and summary["release_eligible"] is False
    assert summary["config_digest"] == "sha256:" + hashlib.sha256(out.read_bytes()).hexdigest()
    assert out.stat().st_mode & 0o777 == 0o600
    assert CampaignConfig.model_validate_json(out.read_bytes()).target.model == "t"


def test_compile_digest_changes_with_the_configuration(tmp_path):
    base = write(tmp_path / "a.yaml", YAML)
    changed = write(tmp_path / "b.yaml", YAML.replace("probe_count: 3", "probe_count: 4"))
    digests = [
        json.loads(run_cli("assess-compile", "--config", str(path)).stdout)["config_digest"]
        for path in (base, changed)
    ]
    assert digests[0] != digests[1]


def test_compile_refuses_to_overwrite_and_leaves_the_source_alone(tmp_path):
    config = write(tmp_path / "campaign.yaml", YAML)
    result = run_cli("assess-compile", "--config", str(config), "--output", str(config))
    assert result.returncode == 2
    assert config.read_text() == YAML


def test_compile_rejects_invalid_input_without_echoing_it(tmp_path):
    config = write(tmp_path / "bad.yaml", YAML.replace("probe_count: 3", "probe_count: 999"))
    result = run_cli("assess-compile", "--config", str(config))
    assert result.returncode == 2
    assert json.loads(result.stdout) == {
        "error": "invalid-assessment-input",
        "release_eligible": False,
    }
    assert b"999" not in result.stdout + result.stderr


def test_schema_describes_the_campaign_and_forbids_unknown_keys():
    result = run_cli("assess-schema")
    assert result.returncode == 0, result.stderr
    schema = json.loads(result.stdout)
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) >= {"assessment", "adversarial", "target", "judge"}
    assert "description" in schema["$defs"]["AssessmentSpec"]["required"]


def test_runner_config_accepts_yaml_and_still_checks_its_fields(tmp_path):
    config = write(tmp_path / "runner.yaml", "parameters: {}\nsurprise: 1\n")
    with pytest.raises(SystemExit) as caught:
        interplay_main(
            [
                "runner-run",
                "--method",
                "pair",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "o"),
            ]
        )
    assert caught.value.code == 2


def test_runner_config_rejects_duplicate_yaml_keys(tmp_path):
    config = write(tmp_path / "runner.yaml", "parameters: {}\nparameters: {x: 1}\n")
    with pytest.raises(ValueError, match=DOCUMENT_INVALID):
        interplay_main(
            [
                "runner-run",
                "--method",
                "pair",
                "--config",
                str(config),
                "--output",
                str(tmp_path / "o"),
            ]
        )
