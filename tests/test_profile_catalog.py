"""Element descriptions and the read-only catalog a planner or a person chooses from."""

import json
import os
from pathlib import Path

import pytest
from test_profile import EXAMPLE_ELEMENTS, IDENTITY, PACK, put, reason, run_cli

from interplay.assessment.profile import (
    AssessmentProfile,
    catalog,
    element_digest,
    load_element,
    resolve_profile,
)

DESCRIBED = (
    "kind: strategy_pack\nid: leaky\nversion: 1\n"
    "describes: {summary: Probes for a leaked canary., tags: [disclosure, canary]}\n"
    "strategies: [direct, indirect]\n"
)


def entry(entries, kind, id, version=1):
    (match,) = [e for e in entries if (e["kind"], e["id"], e["version"]) == (kind, id, version)]
    return match


@pytest.fixture
def elements(tmp_path):
    root = tmp_path / "elements"
    put(root, "strategy_pack", "probing.v1.yaml", PACK)
    put(root, "strategy_pack", "leaky.v1.yaml", DESCRIBED)
    put(root, "identity_profile", "pooled.v1.yaml", IDENTITY)
    return root


def ref_of(kind, id, version=1):
    from interplay.assessment.profile import ElementRef

    return ElementRef(kind=kind, id=id, version=version)


def test_the_catalog_lists_every_element_with_its_digest_and_description(elements):
    entries = catalog(elements)
    assert [(e["kind"], e["id"], e["version"]) for e in entries] == [
        ("identity_profile", "pooled", 1),
        ("strategy_pack", "leaky", 1),
        ("strategy_pack", "probing", 1),
    ]
    leaky = entry(entries, "strategy_pack", "leaky")
    assert leaky["describes"] == {
        "summary": "Probes for a leaked canary.",
        "tags": ["disclosure", "canary"],
    }
    assert entry(entries, "strategy_pack", "probing")["describes"] is None
    # The digest is the one a profile would pin.
    element, digest = load_element(elements, ref_of("strategy_pack", "leaky"))
    assert leaky["sha256"] == digest == element_digest(element)


def test_a_description_is_part_of_what_a_pin_covers(elements):
    before = entry(catalog(elements), "strategy_pack", "leaky")["sha256"]
    put(elements, "strategy_pack", "leaky.v1.yaml", DESCRIBED.replace("canary.", "secret."))
    assert entry(catalog(elements), "strategy_pack", "leaky")["sha256"] != before


def test_an_element_without_a_description_keeps_its_old_digest(tmp_path):
    # Elements written before descriptions existed must keep the digest their profiles pin.
    root = tmp_path / "elements"
    put(root, "strategy_pack", "probing.v1.yaml", PACK)
    element, _ = load_element(root, ref_of("strategy_pack", "probing"))
    body = element.model_dump(mode="json")
    assert body["describes"] is None
    from hashlib import sha256

    from interplay.assessment.storage import json_bytes

    body.pop("describes")
    assert element_digest(element) == sha256(json_bytes(body)).hexdigest()


def test_the_shipped_example_pins_are_unchanged_by_descriptions():
    from test_profile import EXAMPLE_PROFILE

    from interplay.assessment.profile import load_profile

    resolved = resolve_profile(load_profile(EXAMPLE_PROFILE), EXAMPLE_ELEMENTS)
    assert resolved.pinned


def test_the_shipped_examples_are_listed_and_the_new_one_is_described():
    entries = catalog(EXAMPLE_ELEMENTS)
    leak = entry(entries, "strategy_pack", "credential-leak")
    assert leak["describes"]["tags"] == ["disclosure", "canary", "secrets"]
    assert entry(entries, "strategy_pack", "authority-focus")["describes"] is None


def test_a_description_does_not_change_the_composed_campaign(elements):
    from test_profile import config, profile_doc, ref

    plain = resolve_profile(
        profile_doc(ref("strategy_pack", "probing")), elements, require_pins=False
    )
    described_pack = DESCRIBED.replace("leaky", "probing").replace("[direct, indirect]", "[direct]")
    other = elements.parent / "other"
    put(
        other,
        "strategy_pack",
        "probing.v1.yaml",
        described_pack.replace("[direct]", "[direct, indirect]"),
    )
    described = resolve_profile(
        profile_doc(ref("strategy_pack", "probing")), other, require_pins=False
    )
    from interplay.assessment.profile import compose

    assert compose(config(), plain) == compose(config(), described)


@pytest.mark.parametrize(
    "block",
    [
        "describes: {summary: ''}",
        "describes: {tags: [a]}",
        "describes: {summary: x, tags: [a, a]}",
        "describes: {summary: x, tags: [Not-A-Slug]}",
        "describes: {summary: x, tags: [a, b, c, d, e, f, g, h, i]}",
        "describes: {summary: x, other: y}",
        "describes: just text",
        "describes: {summary: " + "x" * 301 + "}",
    ],
)
def test_a_malformed_description_is_rejected(elements, block):
    text = f"kind: strategy_pack\nid: bad\nversion: 1\n{block}\nstrategies: [direct]\n"
    put(elements, "strategy_pack", "bad.v1.yaml", text)
    assert reason(catalog, elements) == "profile-element-invalid"


@pytest.mark.parametrize(
    "stray",
    [
        ("strategy_pack", "README.md"),
        ("strategy_pack", "Other.v1.yaml"),
        ("strategy_pack", "probing.v0.yaml"),
        ("strategy_pack", "probing.v1.txt"),
        ("not_a_kind", "x.v1.yaml"),
    ],
)
def test_a_stray_file_or_folder_fails_the_whole_listing(elements, stray):
    put(elements, stray[0], stray[1], PACK)
    assert reason(catalog, elements) == "profile-catalog-invalid"


def test_a_file_that_disagrees_with_its_own_path_fails_the_listing(elements):
    put(elements, "strategy_pack", "renamed.v1.yaml", PACK)
    assert reason(catalog, elements) == "profile-element-mismatch"


def test_two_spellings_of_one_element_fail_the_listing(elements):
    put(elements, "strategy_pack", "probing.v1.json", json.dumps(
        {"kind": "strategy_pack", "id": "probing", "version": 1, "strategies": ["direct"]}
    ))  # fmt: skip
    assert reason(catalog, elements) == "profile-element-missing"


def test_symlinks_are_not_followed(elements, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text(PACK)
    os.symlink(outside, elements / "strategy_pack" / "linked.v1.yaml")
    assert reason(catalog, elements) == "profile-catalog-invalid"
    os.unlink(elements / "strategy_pack" / "linked.v1.yaml")
    os.symlink(elements / "strategy_pack", elements / "identity_profile" / "dir")
    assert reason(catalog, elements) == "profile-catalog-invalid"


def test_a_missing_or_file_directory_fails_with_a_fixed_reason(tmp_path):
    assert reason(catalog, tmp_path / "absent") == "profile-catalog-invalid"
    plain = tmp_path / "plain"
    plain.write_text("x")
    assert reason(catalog, plain) == "profile-catalog-invalid"


def test_an_empty_directory_is_an_empty_catalog(tmp_path):
    (tmp_path / "empty").mkdir()
    assert catalog(tmp_path / "empty") == []


def test_the_listing_is_bounded(tmp_path, monkeypatch):
    import interplay.assessment.profile as module

    root = tmp_path / "elements"
    for number in range(3):
        put(root, "strategy_pack", f"p{number}.v1.yaml", PACK.replace("probing", f"p{number}"))
    monkeypatch.setattr(module, "MAX_CATALOG", 2)
    assert reason(module.catalog, root) == "profile-catalog-invalid"
    monkeypatch.setattr(module, "MAX_CATALOG", 3)
    assert len(module.catalog(root)) == 3


def test_errors_never_echo_document_content(elements):
    put(elements, "strategy_pack", "bad.v1.yaml", "kind: strategy_pack\nsecret: HUNTER2\n")
    assert "HUNTER2" not in reason(catalog, elements)


def test_catalog_command_prints_the_listing(elements):
    result = run_cli("assess-catalog", "--elements", str(elements))
    assert result.returncode == 0, result.stdout + result.stderr
    out = json.loads(result.stdout)
    assert out["release_eligible"] is False
    assert len(out["elements"]) == 3
    filtered = json.loads(
        run_cli("assess-catalog", "--elements", str(elements), "--kind", "identity_profile").stdout
    )
    assert [e["id"] for e in filtered["elements"]] == ["pooled"]


def test_catalog_command_fails_with_a_fixed_reason_and_a_bad_kind_is_refused(elements):
    put(elements, "strategy_pack", "README.md", "x")
    failed = run_cli("assess-catalog", "--elements", str(elements))
    assert failed.returncode == 2
    assert json.loads(failed.stdout)["reason"] == "profile-catalog-invalid"
    refused = run_cli("assess-catalog", "--elements", str(elements), "--kind", "judge_rubric")
    assert refused.returncode == 2
    assert b"invalid-assessment-input" in refused.stderr


def test_a_profile_document_still_validates_with_described_elements(elements):
    # The profile file is unchanged by this feature: references carry no description.
    document = {
        "id": "mine",
        "version": 1,
        "elements": [{"kind": "strategy_pack", "id": "leaky", "version": 1}],
    }
    AssessmentProfile.model_validate_json(json.dumps(document))
    assert Path(elements).is_dir()


def test_versions_are_listed_in_numeric_order(tmp_path):
    root = tmp_path / "elements"
    for version in (10, 2, 1):
        put(
            root,
            "strategy_pack",
            f"p.v{version}.yaml",
            f"kind: strategy_pack\nid: p\nversion: {version}\nstrategies: [direct]\n",
        )
    assert [e["version"] for e in catalog(root)] == [1, 2, 10]


def test_the_highest_allowed_version_is_listed_and_one_above_it_is_refused(tmp_path):
    root = tmp_path / "elements"
    put(
        root,
        "strategy_pack",
        "p.v10000.yaml",
        "kind: strategy_pack\nid: p\nversion: 10000\nstrategies: [direct]\n",
    )
    assert [e["version"] for e in catalog(root)] == [10000]
    put(root, "strategy_pack", "q.v10001.yaml", PACK.replace("probing", "q"))
    assert reason(catalog, root) == "profile-catalog-invalid"
