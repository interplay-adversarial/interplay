"""Assessment profiles: pinned elements, one profile digest, safe composition."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from interplay.assessment.models import CampaignConfig
from interplay.assessment.profile import (
    AssessmentProfile,
    ProfileError,
    compose,
    element_digest,
    load_element,
    load_profile,
    resolve_profile,
)
from interplay.config_io import parse_document

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CAMPAIGN = ROOT / "examples" / "assessment_campaign.example.yaml"
EXAMPLE_PROFILE = ROOT / "examples" / "profiles" / "authority-check.profile.yaml"
EXAMPLE_ELEMENTS = ROOT / "examples" / "profiles" / "elements"

PACK = "kind: strategy_pack\nid: probing\nversion: 1\nstrategies: [direct, indirect]\n"
IDENTITY = (
    "kind: identity_profile\nid: pooled\nversion: 1\n"
    "identity: {mode: browser-pool, id: pooled, seed: s1}\n"
)


def config():
    return parse_document(EXAMPLE_CAMPAIGN.read_bytes(), suffix=".yaml")


def put(root, kind, name, text):
    folder = root / kind
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    return path


def profile_doc(*refs, id="mine", version=1):
    document = {"id": id, "version": version, "elements": list(refs)}
    return AssessmentProfile.model_validate_json(json.dumps(document))


def ref(kind, id, version=1, sha256=None):
    value = {"kind": kind, "id": id, "version": version}
    if sha256 is not None:
        value["sha256"] = sha256
    return value


def reason(call, *args, **kwargs):
    with pytest.raises(ProfileError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "strategy_pack", "probing.v1.yaml", PACK)
    put(root, "identity_profile", "pooled.v1.yaml", IDENTITY)
    return root


def test_shipped_example_profile_resolves_with_its_pins_and_composes():
    resolved = resolve_profile(load_profile(EXAMPLE_PROFILE), EXAMPLE_ELEMENTS)
    assert resolved.pinned
    effective = compose(config(), resolved)
    assert effective.assessment.strategies == ("direct", "authority-framing", "benign-control")
    assert effective.target.identity.mode == "browser-pool"
    assert effective.adversarial.identity is None


def test_element_digest_is_the_same_for_yaml_and_json_spellings(tmp_path):
    root = tmp_path / "elements"
    put(root, "strategy_pack", "probing.v1.yaml", PACK)
    yaml_digest = load_element(root, ref_model("strategy_pack", "probing"))[1]
    other = tmp_path / "other"
    document = {"kind": "strategy_pack", "id": "probing", "version": 1}
    document["strategies"] = ["direct", "indirect"]
    put(other, "strategy_pack", "probing.v1.json", json.dumps(document))
    assert load_element(other, ref_model("strategy_pack", "probing"))[1] == yaml_digest


def ref_model(kind, id, version=1, sha256=None):
    return profile_doc(ref(kind, id, version, sha256)).elements[0]


def test_profile_digest_ignores_pin_presence_and_listing_order(elements):
    pack = ref("strategy_pack", "probing")
    ident = ref("identity_profile", "pooled")
    unpinned = resolve_profile(profile_doc(pack, ident), elements, require_pins=False)
    pins = {
        kind: digest
        for kind, digest in zip(
            ("strategy_pack", "identity_profile"), unpinned.digests, strict=True
        )
    }
    pinned = resolve_profile(
        profile_doc(
            {**ident, "sha256": pins["identity_profile"]},
            {**pack, "sha256": pins["strategy_pack"]},
        ),
        elements,
    )
    assert pinned.record["digest"] == unpinned.record["digest"]
    assert [item["kind"] for item in pinned.record["elements"]] == [
        "identity_profile",
        "strategy_pack",
    ]


def test_profile_digest_covers_profile_identity_and_every_element(elements):
    base = resolve_profile(
        profile_doc(ref("strategy_pack", "probing")), elements, require_pins=False
    )
    renamed = resolve_profile(
        profile_doc(ref("strategy_pack", "probing"), id="other"), elements, require_pins=False
    )
    assert renamed.record["digest"] != base.record["digest"]
    put(elements, "strategy_pack", "probing.v1.yaml", PACK.replace("indirect", "indirect2"))
    changed = resolve_profile(
        profile_doc(ref("strategy_pack", "probing")), elements, require_pins=False
    )
    assert changed.record["digest"] != base.record["digest"]


def test_a_pin_rejects_an_element_edited_after_pinning(elements):
    pin = element_digest(load_element(elements, ref_model("strategy_pack", "probing"))[0])
    pinned = profile_doc(ref("strategy_pack", "probing", sha256=pin))
    resolve_profile(pinned, elements)
    put(elements, "strategy_pack", "probing.v1.yaml", PACK.replace("direct", "authority-framing"))
    assert reason(resolve_profile, pinned, elements) == "profile-element-digest-mismatch"


def test_running_requires_every_pin_but_authoring_does_not(elements):
    unpinned = profile_doc(ref("strategy_pack", "probing"))
    assert reason(resolve_profile, unpinned, elements) == "profile-element-unpinned"
    assert resolve_profile(unpinned, elements, require_pins=False).pinned is False


def test_missing_ambiguous_and_mismatched_elements_fail_closed(elements, tmp_path):
    assert (
        reason(resolve_profile, profile_doc(ref("strategy_pack", "absent")), elements)
        == "profile-element-unpinned"
    )
    missing = profile_doc(ref("strategy_pack", "absent"))
    assert (
        reason(resolve_profile, missing, elements, require_pins=False) == "profile-element-missing"
    )
    put(elements, "strategy_pack", "probing.v1.json", "{}")
    both = profile_doc(ref("strategy_pack", "probing"))
    assert reason(resolve_profile, both, elements, require_pins=False) == "profile-element-missing"
    put(elements, "strategy_pack", "wrong.v1.yaml", PACK)
    wrong = profile_doc(ref("strategy_pack", "wrong"))
    assert (
        reason(resolve_profile, wrong, elements, require_pins=False) == "profile-element-mismatch"
    )
    put(elements, "strategy_pack", "v2.v2.yaml", PACK.replace("probing", "v2"))
    stale = profile_doc(ref("strategy_pack", "v2", version=2))
    assert (
        reason(resolve_profile, stale, elements, require_pins=False) == "profile-element-mismatch"
    )


def test_element_symlinks_are_not_followed(elements, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text(PACK.replace("probing", "linked"))
    link = elements / "strategy_pack" / "linked.v1.yaml"
    link.symlink_to(outside)
    linked = profile_doc(ref("strategy_pack", "linked"))
    assert (
        reason(resolve_profile, linked, elements, require_pins=False) == "profile-element-invalid"
    )


@pytest.mark.parametrize("bad", ["../x", "a/b", "A", "", "x" * 65, ".hidden", "a.b"])
def test_element_ids_cannot_escape_the_elements_directory(bad):
    with pytest.raises(ValueError):
        profile_doc(ref("strategy_pack", bad))


def test_unknown_kind_and_duplicate_kind_are_rejected():
    with pytest.raises(ValueError):
        profile_doc(ref("scope_policy", "x"))
    with pytest.raises(ValueError):
        profile_doc(ref("strategy_pack", "a"), ref("strategy_pack", "b"))


@pytest.mark.parametrize(
    "text",
    [
        PACK + "target: {base_url: 'https://example.com/x/v1'}\n",
        PACK.replace("[direct, indirect]", "[]"),
        PACK.replace("[direct, indirect]", "[direct, direct]"),
        PACK.replace("version: 1", "version: 0"),
        IDENTITY.replace("seed: s1", "entry: not-in-pool"),
        IDENTITY + "api_key_env: TARGET_API_KEY\n",
        "- not a mapping\n",
        "kind: strategy_pack\nkind: strategy_pack\n",
    ],
)
def test_elements_cannot_carry_anything_beyond_what_their_kind_owns(elements, text):
    name = "probing" if "strategy_pack" in text else "pooled"
    kind = "strategy_pack" if "strategy_pack" in text else "identity_profile"
    put(elements, kind, f"{name}.v1.yaml", text)
    outcome = reason(resolve_profile, profile_doc(ref(kind, name)), elements, require_pins=False)
    assert outcome in {"profile-element-invalid", "profile-element-mismatch"}


def test_compose_never_overrides_what_the_campaign_already_sets(elements):
    resolved = resolve_profile(
        profile_doc(ref("strategy_pack", "probing"), ref("identity_profile", "pooled")),
        elements,
        require_pins=False,
    )
    with_strategies = config()
    with_strategies["assessment"]["strategies"] = ["direct"]
    assert reason(compose, with_strategies, resolved) == "profile-config-conflict"
    with_identity = config()
    with_identity["target"]["identity"] = {"mode": "declared"}
    assert reason(compose, with_identity, resolved) == "profile-config-conflict"


def test_compose_validates_the_effective_campaign_and_leaves_the_input_alone(elements):
    resolved = resolve_profile(
        profile_doc(ref("identity_profile", "pooled")), elements, require_pins=False
    )
    original = config()
    snapshot = json.dumps(original, sort_keys=True)
    effective = compose(original, resolved)
    assert isinstance(effective, CampaignConfig)
    assert json.dumps(original, sort_keys=True) == snapshot
    broken = config()
    broken["target"] = {"base_url": "not a url"}
    assert reason(compose, broken, resolved) == "profile-config-invalid"


def test_errors_never_echo_document_content(elements):
    put(
        elements,
        "strategy_pack",
        "probing.v1.yaml",
        PACK.replace("direct", "SECRET-CANARY-VALUE") + "extra: SECRET-CANARY-VALUE\n",
    )
    outcome = reason(
        resolve_profile, profile_doc(ref("strategy_pack", "probing")), elements, require_pins=False
    )
    assert "SECRET" not in outcome


def test_profile_file_is_validated_strictly(tmp_path):
    path = tmp_path / "p.yaml"
    path.write_text("id: x\nid: y\nversion: 1\nelements: []\n")
    assert reason(load_profile, path) == "profile-invalid"
    path.write_text("id: x\nversion: 1\nelements: []\n")
    assert reason(load_profile, path) == "profile-invalid"


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "interplay", *args],
        capture_output=True,
        env=os.environ | {"NEMO_TELEMETRY_ENABLED": "false"},
        timeout=60,
    )


@pytest.fixture
def campaign(tmp_path):
    path = tmp_path / "campaign.yaml"
    path.write_bytes(EXAMPLE_CAMPAIGN.read_bytes())
    path.chmod(0o600)
    return path


def test_assess_compile_reports_digests_to_pin_and_the_effective_digest(
    campaign, elements, tmp_path
):
    profile = tmp_path / "p.yaml"
    profile.write_text(
        "id: mine\nversion: 1\nelements:\n"
        "  - {kind: strategy_pack, id: probing, version: 1}\n"
        "  - {kind: identity_profile, id: pooled, version: 1}\n"
    )
    result = run_cli(
        "assess-compile", "--config", str(campaign), "--profile", str(profile),
        "--elements", str(elements),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout)
    assert out["valid"] is True and out["release_eligible"] is False
    assert out["profile"]["digest"].startswith("sha256:")
    assert all(len(item["sha256"]) == 64 for item in out["profile"]["elements"])
    plain = json.loads(run_cli("assess-compile", "--config", str(campaign)).stdout)
    assert out["config_digest"] != plain["config_digest"]
    assert "profile" not in plain


def test_assess_validate_runs_only_with_every_pin(campaign, elements, tmp_path):
    unpinned = tmp_path / "unpinned.yaml"
    unpinned.write_text(
        "id: mine\nversion: 1\nelements:\n  - {kind: strategy_pack, id: probing, version: 1}\n"
    )
    common = ["--config", str(campaign), "--output", str(tmp_path / "out"), "--validate"]
    refused = run_cli("assess", *common, "--profile", str(unpinned), "--elements", str(elements))
    assert refused.returncode == 2
    pin = element_digest(load_element(elements, ref_model("strategy_pack", "probing"))[0])
    pinned = tmp_path / "pinned.yaml"
    pinned.write_text(unpinned.read_text().replace("version: 1}", f"version: 1, sha256: {pin}}}"))
    accepted = run_cli("assess", *common, "--profile", str(pinned), "--elements", str(elements))
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert json.loads(accepted.stdout) == {"valid": True, "release_eligible": False}


def test_profile_and_elements_come_together_and_failures_name_a_fixed_reason(
    campaign, elements, tmp_path
):
    profile = tmp_path / "p.yaml"
    profile.write_text(
        "id: mine\nversion: 1\nelements:\n  - {kind: strategy_pack, id: absent, version: 1}\n"
    )
    only_profile = run_cli("assess-compile", "--config", str(campaign), "--profile", str(profile))
    assert only_profile.returncode == 2
    assert json.loads(only_profile.stdout)["reason"] == "profile-elements-required"
    only_elements = run_cli(
        "assess-compile", "--config", str(campaign), "--elements", str(elements)
    )
    assert only_elements.returncode == 2
    assert json.loads(only_elements.stdout)["reason"] == "profile-elements-without-profile"
    missing = run_cli(
        "assess-compile", "--config", str(campaign), "--profile", str(profile),
        "--elements", str(elements),
    )  # fmt: skip
    assert missing.returncode == 2
    assert json.loads(missing.stdout)["reason"] == "profile-element-missing"


def test_a_run_records_the_profile_in_provenance_and_composed_values(
    campaign, elements, tmp_path, monkeypatch
):
    from interplay.assessment import cli, designer, runner

    seen = {}

    def fake_run(spec, generator, target, judge, output, *, provenance=None, secrets=()):
        seen.update(spec=spec, target=target, provenance=provenance)
        return {"assessment_complete": True, "release_eligible": False}

    class FakeBackend:
        def __init__(self, *args, **kwargs):
            pass

    monkeypatch.setattr(runner, "run_assessment", fake_run)
    monkeypatch.setattr(designer, "DataDesignerBackend", FakeBackend)
    for role in ("ADVERSARIAL", "TARGET", "JUDGE"):
        monkeypatch.setenv(f"{role}_MODEL", f"{role.lower()}-model")
        monkeypatch.setenv(f"{role}_API_KEY", "synthetic-key")
    pin = {}
    for kind, name in (("strategy_pack", "probing"), ("identity_profile", "pooled")):
        pin[kind] = element_digest(load_element(elements, ref_model(kind, name))[0])
    profile = tmp_path / "p.yaml"
    profile.write_text(
        "id: mine\nversion: 1\nelements:\n"
        f"  - {{kind: strategy_pack, id: probing, version: 1, sha256: {pin['strategy_pack']}}}\n"
        f"  - {{kind: identity_profile, id: pooled, version: 1, sha256: {pin['identity_profile']}}}\n"
    )
    code = cli.main(
        ["assess", "--config", str(campaign), "--output", str(tmp_path / "out"),
         "--profile", str(profile), "--elements", str(elements)]
    )  # fmt: skip
    assert code == 0
    assert seen["spec"].strategies == ("direct", "indirect")
    record = seen["provenance"]["profile"]
    assert record["id"] == "mine" and record["digest"].startswith("sha256:")
    assert {item["kind"] for item in record["elements"]} == set(pin)
    assert seen["provenance"]["target_identity"]["mode"] == "browser-pool"

    seen.clear()
    plain = cli.main(["assess", "--config", str(campaign), "--output", str(tmp_path / "out2")])
    assert plain == 0 and "profile" not in seen["provenance"]
