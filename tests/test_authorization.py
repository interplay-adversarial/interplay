"""The run authorization verifier: every way a record can be wrong, and the exact boundaries.

Records are signed with a throwaway key made for each test. The verifier has no test mode.
"""

import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from interplay.assessment import authorization as authz
from interplay.assessment.authorization import (
    DOMAIN,
    MAX_RECORD_BYTES,
    AuthorizationError,
    canonical_bytes,
    canonical_origin,
    check_identity,
    load_pins,
    verify_authorization,
)
from interplay.assessment.load import LoadShape

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
RUN = "a" * 32
AUTH = "b" * 32
URL = "http://127.0.0.1:9000/chat/completions"
ORIGIN = "http://127.0.0.1:9000"
SHAPE = LoadShape(requests=50, concurrency=2, requests_per_second=4)


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_record(**changes) -> dict:
    record = {
        "authorization_id": AUTH,
        "run_id": RUN,
        "purpose": "load",
        "origin": ORIGIN,
        "not_before": stamp(NOW - timedelta(seconds=30)),
        "not_after": stamp(NOW - timedelta(seconds=30) + timedelta(minutes=30)),
        "ceilings": {"max_concurrency": 4, "max_requests_per_second": 8, "max_requests": 100},
        "identity": "default",
        "requester": "william",
        "approver": "william",
        "approval_mode": "self",
        "request_digest": "sha256:" + "c" * 64,
        "key_id": "authorizer-1",
        "issued_at": stamp(NOW - timedelta(seconds=30)),
    }
    record.update(changes)
    return record


def sign(key: Ed25519PrivateKey, record: dict, *, domain: bytes = DOMAIN, **envelope) -> bytes:
    document = {
        "record": record,
        "algorithm": "Ed25519",
        "signature": key.sign(domain + canonical_bytes(record)).hex(),
    }
    document.update(envelope)
    return json.dumps(document).encode()


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


def check(key, raw=None, *, record=None, pins=None, **overrides):
    """Verify with defaults that pass, changing only what a test names."""
    if raw is None:
        raw = sign(key, record if record is not None else make_record())
    arguments = {
        "pins": pins if pins is not None else {"authorizer-1": key.public_key()},
        "now": NOW,
        "target_url": URL,
        "run_id": RUN,
        "shape": SHAPE,
        "accept_self": True,
    }
    arguments.update(overrides)
    return verify_authorization(raw, **arguments)


def refused(reason, key, raw=None, **kwargs):
    with pytest.raises(AuthorizationError) as caught:
        check(key, raw, **kwargs)
    assert str(caught.value) == reason
    assert caught.value.reason == reason


# --- a good record ---------------------------------------------------------------------------


def test_a_good_record_is_accepted(key):
    result = check(key)
    assert result.record.authorization_id == AUTH
    assert result.record.run_id == RUN
    assert result.not_after - result.not_before == timedelta(minutes=30)
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", result.digest)


def test_the_digest_follows_the_record_and_not_the_signature_or_spacing(key):
    first = check(key)
    spaced = json.dumps(json.loads(sign(key, make_record())), indent=4).encode()
    assert check(key, spaced).digest == first.digest
    assert check(key, record=make_record(requester="someone")).digest != first.digest


def test_separate_mode_needs_no_configuration(key):
    record = make_record(approval_mode="separate", approver="alice")
    assert check(key, record=record, accept_self=False).record.approver == "alice"


def test_every_reason_code_is_covered_by_a_test():
    source = Path(__file__).read_text()
    for reason in authz.REASONS:
        assert f'"{reason}"' in source, reason


def test_an_unknown_reason_cannot_be_raised():
    with pytest.raises(ValueError, match="authorization-reason-unknown"):
        AuthorizationError("made-up")


def test_a_refusal_never_repeats_the_record(key):
    secret = "sensitive-origin.example"
    record = make_record(origin=f"http://{secret}:9000")
    with pytest.raises(AuthorizationError) as caught:
        check(key, record=record)
    assert secret not in str(caught.value) and secret not in repr(caught.value)


# --- size and shape --------------------------------------------------------------------------


def test_a_record_over_the_size_limit_is_refused(key):
    raw = sign(key, make_record()) + b" " * MAX_RECORD_BYTES
    refused("authorization-too-large", key, raw)


def test_a_record_exactly_at_the_size_limit_is_still_read(key):
    raw = sign(key, make_record())
    raw += b" " * (MAX_RECORD_BYTES - len(raw))
    assert len(raw) == MAX_RECORD_BYTES == 16384
    assert check(key, raw).record.run_id == RUN


def test_a_record_one_byte_over_the_size_limit_is_refused(key):
    raw = sign(key, make_record())
    raw += b" " * (MAX_RECORD_BYTES + 1 - len(raw))
    assert len(raw) == 16385
    refused("authorization-too-large", key, raw)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_number_is_refused_by_the_parser_itself(constant):
    with pytest.raises(AuthorizationError) as caught:
        authz._parse(f'{{"a": {constant}}}'.encode())
    assert str(caught.value) == "authorization-malformed"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[]",
        b'"text"',
        b"\xff\xfe",
        b'{"record": {}, "record": {}}',
        b'{"record": NaN}',
        b"[" * 10000,
    ],
)
def test_input_that_is_not_a_record_document_is_malformed(key, raw):
    refused("authorization-malformed", key, raw)


def test_a_duplicate_key_inside_the_record_is_malformed(key):
    good = sign(key, make_record()).decode()
    doubled = good.replace('"purpose": "load"', '"purpose": "load", "purpose": "load"')
    assert doubled != good
    refused("authorization-malformed", key, doubled.encode())


def test_an_undeclared_field_in_the_envelope_is_malformed(key):
    refused("authorization-malformed", key, sign(key, make_record(), extra="field"))


def test_an_undeclared_field_in_the_record_is_malformed(key):
    refused("authorization-malformed", key, sign(key, make_record(unknown="field")))


@pytest.mark.parametrize("name", list(make_record()))
def test_every_record_field_is_required(key, name):
    record = make_record()
    del record[name]
    refused("authorization-malformed", key, sign(key, record))


@pytest.mark.parametrize(
    "changes",
    [
        {"authorization_id": "short"},
        {"authorization_id": "B" * 32},
        {"run_id": "z" * 32},
        {"identity": "anything"},
        {"approval_mode": "other"},
        {"request_digest": "c" * 64},
        {"request_digest": "sha256:" + "C" * 64},
        {"key_id": ""},
        {"key_id": "has space"},
        {"requester": "x" * 65},
        {"purpose": ""},
        {"origin": ""},
        {"not_before": "2026-12-03T11:59:30+00:00"},
        {"not_before": "2026-12-03T11:59:30.5Z"},
        {"not_before": "2026-12-03 11:59:30Z"},
        {"not_after": "2026-13-03T11:59:30Z"},
        {"issued_at": 1764763170},
        {"ceilings": {"max_concurrency": 4, "max_requests_per_second": 8}},
        {
            "ceilings": {
                "max_concurrency": 4,
                "max_requests_per_second": 8,
                "max_requests": 100,
                "x": 1,
            }
        },
        {"ceilings": {"max_concurrency": "4", "max_requests_per_second": 8, "max_requests": 100}},
        {"ceilings": {"max_concurrency": 4.0, "max_requests_per_second": 8, "max_requests": 100}},
        {"ceilings": {"max_concurrency": True, "max_requests_per_second": 8, "max_requests": 100}},
        {"ceilings": {"max_concurrency": 0, "max_requests_per_second": 8, "max_requests": 100}},
    ],
)
def test_a_field_with_the_wrong_form_is_malformed(key, changes):
    refused("authorization-malformed", key, sign(key, make_record(**changes)))


def test_a_wrong_algorithm_or_signature_form_is_malformed(key):
    refused("authorization-malformed", key, sign(key, make_record(), algorithm="RSA"))
    refused("authorization-malformed", key, sign(key, make_record(), signature="00" * 63))
    refused("authorization-malformed", key, sign(key, make_record(), signature="G" * 128))


# --- key and signature -----------------------------------------------------------------------


def test_a_key_id_that_is_not_pinned_is_refused(key):
    refused("authorization-unknown-key", key, pins={"authorizer-2": key.public_key()})
    refused("authorization-unknown-key", key, pins={})


def test_a_record_signed_by_another_key_is_refused(key):
    other = Ed25519PrivateKey.generate()
    refused("authorization-bad-signature", key, sign(other, make_record()))


def test_an_edited_record_is_refused(key):
    good = json.loads(sign(key, make_record()))
    good["record"]["ceilings"]["max_requests"] = 99
    refused("authorization-bad-signature", key, json.dumps(good).encode())
    good = json.loads(sign(key, make_record()))
    good["record"]["origin"] = "http://127.0.0.1:9001"
    refused("authorization-bad-signature", key, json.dumps(good).encode())


def test_a_signature_made_under_another_domain_is_refused(key):
    other_domain = b"agent-boundary-gate/finding-event/1\0"
    refused("authorization-bad-signature", key, sign(key, make_record(), domain=other_domain))
    refused("authorization-bad-signature", key, sign(key, make_record(), domain=b""))
    refused("authorization-bad-signature", key, sign(key, make_record(), domain=DOMAIN[:-1]))


def test_the_signed_form_is_sorted_compact_json_of_the_record(key):
    record = make_record()
    compact = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    assert canonical_bytes(record) == compact
    pretty = json.dumps(record, sort_keys=True, indent=2).encode()
    raw = json.dumps(
        {"record": record, "algorithm": "Ed25519", "signature": key.sign(DOMAIN + pretty).hex()}
    ).encode()
    refused("authorization-bad-signature", key, raw)


def test_the_envelope_carries_no_key_to_trust(key):
    # A record that names a key the verifier does not pin is refused even if it is self-consistent.
    stranger = Ed25519PrivateKey.generate()
    record = make_record(key_id="stranger")
    refused("authorization-unknown-key", key, sign(stranger, record))


# --- approval mode, time ----------------------------------------------------------------------


def test_self_approval_is_refused_unless_the_verifier_accepts_it(key):
    refused("authorization-self-not-accepted", key, accept_self=False)


def test_a_record_issued_in_the_future_is_refused(key):
    record = make_record(issued_at=stamp(NOW + timedelta(seconds=1)))
    refused("authorization-issued-in-future", key, record=record)
    assert check(key, record=make_record(issued_at=stamp(NOW)))


def test_not_before_is_inclusive(key):
    start = stamp(NOW)
    on_time = make_record(not_before=start, not_after=stamp(NOW + timedelta(minutes=5)))
    assert check(key, record=on_time)
    late = stamp(NOW + timedelta(seconds=1))
    record = make_record(not_before=late, not_after=stamp(NOW + timedelta(minutes=5)))
    refused("authorization-not-yet-valid", key, record=record)


def test_not_after_is_exclusive_and_has_no_grace(key):
    record = make_record(not_before=stamp(NOW - timedelta(minutes=5)))
    last = stamp(NOW + timedelta(seconds=1))
    assert check(key, record=make_record(not_before=record["not_before"], not_after=last))
    closed = make_record(not_before=record["not_before"], not_after=stamp(NOW))
    refused("authorization-expired", key, record=closed)
    long_gone = make_record(
        not_before=stamp(NOW - timedelta(hours=2)), not_after=stamp(NOW - timedelta(hours=1))
    )
    refused("authorization-expired", key, record=long_gone)


def test_the_window_may_be_exactly_an_hour_and_no_longer(key):
    start = NOW - timedelta(minutes=10)
    exact = make_record(not_before=stamp(start), not_after=stamp(start + timedelta(seconds=3600)))
    assert check(key, record=exact)
    over = make_record(not_before=stamp(start), not_after=stamp(start + timedelta(seconds=3601)))
    refused("authorization-window-too-long", key, record=over)


def test_a_window_that_ends_before_it_starts_is_invalid(key):
    same = make_record(not_before=stamp(NOW), not_after=stamp(NOW))
    refused("authorization-window-invalid", key, record=same)
    backwards = make_record(not_before=stamp(NOW), not_after=stamp(NOW - timedelta(seconds=1)))
    refused("authorization-window-invalid", key, record=backwards)


def test_a_naive_clock_is_a_programming_error(key):
    with pytest.raises(ValueError, match="timezone-aware"):
        check(key, now=datetime(2026, 12, 3, 12, 0, 0))


# --- purpose, origin, run ---------------------------------------------------------------------


def test_only_the_load_purpose_is_accepted(key):
    refused("authorization-wrong-purpose", key, record=make_record(purpose="adversary-lab"))
    refused("authorization-wrong-purpose", key, record=make_record(purpose="Load"))


@pytest.mark.parametrize(
    "target",
    [
        "https://127.0.0.1:9000/chat/completions",  # scheme
        "http://127.0.0.2:9000/chat/completions",  # host
        "http://127.0.0.1:9001/chat/completions",  # port
        "http://localhost:9000/chat/completions",  # a name is not its address
        "http://127.0.0.1/chat/completions",  # default port is 80
        "http://user@127.0.0.1:9000/chat/completions",  # userinfo
        "ftp://127.0.0.1:9000/x",
        "",
    ],
)
def test_a_target_that_is_not_the_recorded_origin_is_refused(key, target):
    refused("authorization-wrong-origin", key, target_url=target)


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:9000/",  # path
        "http://127.0.0.1:9000/chat",
        "http://127.0.0.1:9000?x=1",  # query
        "http://user:pw@127.0.0.1:9000",  # userinfo
        "http://127.0.0.1",  # port not written
        "HTTP://127.0.0.1:9000",  # not canonical
        "http://*.example.com:9000",  # wildcard
        "http://127.0.0.1:9000 ",  # space
        "http://127.0.0.1:9000,http://127.0.0.1:9001",  # a list
        "127.0.0.1:9000",  # no scheme
    ],
)
def test_a_recorded_origin_must_be_exactly_canonical(key, origin):
    refused("authorization-wrong-origin", key, record=make_record(origin=origin))


def test_a_default_port_in_the_target_matches_a_recorded_explicit_port(key):
    record = make_record(origin="https://target.example:443")
    assert check(key, record=record, target_url="https://target.example/v1/chat/completions")
    other = make_record(origin="https://target.example:8443")
    refused("authorization-wrong-origin", key, record=other, target_url="https://target.example/v1")


def test_host_case_in_the_target_url_does_not_change_the_origin(key):
    record = make_record(origin="https://target.example:443")
    assert check(key, record=record, target_url="https://TARGET.Example/v1")


def test_an_ipv6_origin_is_compared_in_brackets(key):
    record = make_record(origin="http://[::1]:9000")
    assert check(key, record=record, target_url="http://[::1]:9000/chat/completions")
    refused("authorization-wrong-origin", key, record=record, target_url=URL)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://127.0.0.1:9000/chat/completions?x=1#y", "http://127.0.0.1:9000"),
        ("https://Example.COM/a/b", "https://example.com:443"),
        ("http://example.com:80/", "http://example.com:80"),
        ("http://[::1]/", "http://[::1]:80"),
    ],
)
def test_canonical_origin(url, origin):
    assert canonical_origin(url) == origin


@pytest.mark.parametrize(
    "url",
    [
        "",
        "example.com",
        "http://",
        "http://..:80",
        "http://-bad.example",
        "http://example.com.",
        "http://exa mple.com",
        "http://example.com:0",
        "http://example.com:65536",
        "http://example.com:abc",
        "http://example.com\n:80",
        "http://exämple.com",
        "http://a@example.com",
        "gopher://example.com",
        "http://" + "a" * 300 + ".example",
        "http://example.com/" + "p" * 3000,
    ],
)
def test_canonical_origin_refuses_what_is_not_an_origin(url):
    with pytest.raises(ValueError, match="origin-invalid|invalid|Port"):
        canonical_origin(url)


def test_a_record_for_another_run_is_refused(key):
    refused("authorization-wrong-run", key, run_id="d" * 32)
    refused("authorization-wrong-run", key, run_id="")


# --- ceilings ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ceilings",
    [
        {"max_concurrency": 5, "max_requests_per_second": 8, "max_requests": 100},
        {"max_concurrency": 4, "max_requests_per_second": 9, "max_requests": 100},
        {"max_concurrency": 4, "max_requests_per_second": 8, "max_requests": 101},
    ],
)
def test_a_record_may_not_grant_more_than_the_code_ceilings(key, ceilings):
    refused("authorization-ceilings-above-limit", key, record=make_record(ceilings=ceilings))


def test_the_planned_shape_may_not_exceed_the_recorded_ceilings(key):
    low = {"max_concurrency": 2, "max_requests_per_second": 4, "max_requests": 50}
    assert check(key, record=make_record(ceilings=low))  # equal to the shape is allowed
    for name, value in (
        ("max_concurrency", 1),
        ("max_requests_per_second", 3),
        ("max_requests", 49),
    ):
        tighter = {**low, name: value}
        refused("authorization-shape-exceeds-ceilings", key, record=make_record(ceilings=tighter))


def test_a_fractional_rate_is_compared_without_rounding(key):
    rate = LoadShape(requests=10, concurrency=1, requests_per_second=4.5)
    low = {"max_concurrency": 1, "max_requests_per_second": 4, "max_requests": 10}
    refused(
        "authorization-shape-exceeds-ceilings", key, record=make_record(ceilings=low), shape=rate
    )


# --- identity ---------------------------------------------------------------------------------


def test_a_pooled_identity_needs_a_record_that_says_pooled(key):
    default = check(key)
    check_identity(default, pooled=False)
    with pytest.raises(AuthorizationError) as caught:
        check_identity(default, pooled=True)
    assert str(caught.value) == "load-identity-not-authorized"
    pooled = check(key, record=make_record(identity="pooled"))
    check_identity(pooled, pooled=True)
    check_identity(pooled, pooled=False)


# --- order of checks --------------------------------------------------------------------------


def test_a_forged_record_is_refused_for_its_signature_before_anything_else(key):
    stranger = Ed25519PrivateKey.generate()
    record = make_record(purpose="adversary-lab", origin="http://elsewhere.example:1")
    refused("authorization-bad-signature", key, sign(stranger, record))


def test_signature_comes_before_the_content_checks(key):
    # Valid signature, then the first content failure wins: approval mode before time.
    record = make_record(issued_at=stamp(NOW + timedelta(hours=1)))
    refused("authorization-self-not-accepted", key, record=record, accept_self=False)


# --- the pins file ----------------------------------------------------------------------------


def write_pins(tmp_path, document, mode=0o644):
    path = tmp_path / "pins.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    os.chmod(path, mode)
    return path


def public_hex(key):
    from cryptography.hazmat.primitives import serialization

    return (
        key.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )


def test_pins_load_and_verify(tmp_path, key):
    path = write_pins(tmp_path, {"role": "authorizer", "keys": {"authorizer-1": public_hex(key)}})
    pins = load_pins(path)
    assert check(key, pins=pins).record.key_id == "authorizer-1"


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        "[]",
        {"role": "recorder", "keys": {"k": "0" * 64}},
        {"role": "approver", "keys": {"k": "0" * 64}},
        {"keys": {"k": "0" * 64}},
        {"role": "authorizer"},
        {"role": "authorizer", "keys": {}},
        {"role": "authorizer", "keys": []},
        {"role": "authorizer", "keys": {"k": "0" * 63}},
        {"role": "authorizer", "keys": {"k": "G" * 64}},
        {"role": "authorizer", "keys": {"k": 5}},
        {"role": "authorizer", "keys": {"bad id": "0" * 64}},
        {"role": "authorizer", "keys": {"k": "0" * 64}, "extra": 1},
        {"role": "authorizer", "keys": {f"k{i}": "0" * 64 for i in range(17)}},
    ],
)
def test_malformed_pins_are_refused(tmp_path, document):
    with pytest.raises(AuthorizationError) as caught:
        load_pins(write_pins(tmp_path, document))
    assert str(caught.value) == "authorization-pins-invalid"


def test_sixteen_pins_are_allowed(tmp_path):
    keys = {f"k{i}": public_hex(Ed25519PrivateKey.generate()) for i in range(16)}
    assert len(load_pins(write_pins(tmp_path, {"role": "authorizer", "keys": keys}))) == 16


def test_a_missing_or_oversized_pins_file_is_refused(tmp_path):
    with pytest.raises(AuthorizationError) as caught:
        load_pins(tmp_path / "absent.json")
    assert str(caught.value) == "authorization-pins-invalid"
    big = write_pins(tmp_path, " " * (authz.MAX_PINS_BYTES + 1))
    with pytest.raises(AuthorizationError) as caught:
        load_pins(big)
    assert str(caught.value) == "authorization-pins-invalid"


@pytest.mark.parametrize("mode", [0o664, 0o646, 0o666, 0o622])
def test_a_pins_file_others_can_write_is_refused(tmp_path, key, mode):
    path = write_pins(
        tmp_path, {"role": "authorizer", "keys": {"authorizer-1": public_hex(key)}}, mode
    )
    with pytest.raises(AuthorizationError) as caught:
        load_pins(path)
    assert str(caught.value) == "authorization-pins-insecure"


def test_the_mode_checked_is_the_mode_of_the_file_that_is_read(tmp_path, key, monkeypatch):
    path = write_pins(
        tmp_path, {"role": "authorizer", "keys": {"authorizer-1": public_hex(key)}}, 0o666
    )

    def no_path_stat(self, *args, **kwargs):
        raise AssertionError("the mode was read from the path, not from the open file")

    monkeypatch.setattr(Path, "stat", no_path_stat)
    with pytest.raises(AuthorizationError) as caught:
        load_pins(path)
    assert str(caught.value) == "authorization-pins-insecure"


def test_a_directory_is_not_a_pins_file(tmp_path):
    with pytest.raises(AuthorizationError) as caught:
        load_pins(tmp_path)
    assert str(caught.value) == "authorization-pins-invalid"


@pytest.mark.parametrize("mode", [0o644, 0o444, 0o600, 0o640])
def test_a_pins_file_that_is_read_only_to_others_is_accepted(tmp_path, key, mode):
    path = write_pins(
        tmp_path, {"role": "authorizer", "keys": {"authorizer-1": public_hex(key)}}, mode
    )
    assert "authorizer-1" in load_pins(path)


# --- no private key material in the tree ------------------------------------------------------


def test_no_private_key_block_is_shipped_in_code_docs_or_tests():
    marker = re.compile("-----BEGIN (?:[A-Z0-9]+ )?PRIVATE " + "KEY-----")
    root = Path(__file__).resolve().parent.parent
    skip = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
    hits = []
    for path in root.rglob("*"):
        if skip & set(path.relative_to(root).parts) or not path.is_file():
            continue
        if path.suffix in {".py", ".md", ".json", ".yaml", ".yml", ".toml", ".txt", ".pem", ".cfg"}:
            try:
                text = path.read_text(errors="ignore")
            except OSError:
                continue
            if marker.search(text):
                hits.append(str(path.relative_to(root)))
    assert hits == []
