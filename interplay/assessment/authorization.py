"""Offline verification of a run authorization record (Gate ADR-0009, Interplay ADR-0001).

A load run may start only when it holds a record that the gate's authorizer key signed. This
module checks one. It reads a record and a set of pinned public keys, and it answers with a
``VerifiedAuthorization`` or raises ``AuthorizationError`` with one fixed reason code. It does
not read a clock, open a socket or read a file other than through ``read_bounded``, and it has
no mode that skips a check: tests sign with a throwaway key like anyone else.

Wire format (the contract shared with the gate, which Interplay must not import)::

    {"record": {...}, "algorithm": "Ed25519", "signature": "<128 hex characters>"}

The signature covers ``DOMAIN`` followed by the record as sorted, compact UTF-8 JSON. The
record is canonicalized from the parsed document, not from a model re-dump, so no date or
number formatting can differ between the two sides. Timestamps are UTC to the second and end
in ``Z``. The origin is ``scheme://host:port`` with the port always written and the host in
lower case.

Checks run in this order and the first failure wins: size, shape, pinned key, signature,
``approval_mode``, ``issued_at``, window, purpose, origin, run, ceilings. The key is looked up
before the signature check because there is nothing to verify a signature with otherwise.

What a valid record shows: someone holding the authorizer key signed that this run may send
this much traffic to this origin in this window. It does not show that the target's owner
agreed, and it cannot stop a person who holds the key or one who edits this code.
"""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field, ValidationError

from .load import (
    MAX_CONCURRENCY,
    MAX_REQUESTS,
    MAX_REQUESTS_PER_SECOND,
    MAX_WINDOW_SECONDS,
    LoadShape,
)
from .models import StrictModel

DOMAIN = b"agent-boundary-gate/run-authorization/1\0"
MAX_RECORD_BYTES = 16 * 1024
MAX_PINS_BYTES = 64 * 1024
MAX_PINNED_KEYS = 16

REASONS = frozenset(
    {
        "authorization-too-large",
        "authorization-malformed",
        "authorization-unknown-key",
        "authorization-bad-signature",
        "authorization-self-not-accepted",
        "authorization-issued-in-future",
        "authorization-window-invalid",
        "authorization-window-too-long",
        "authorization-not-yet-valid",
        "authorization-expired",
        "authorization-wrong-purpose",
        "authorization-wrong-origin",
        "authorization-wrong-run",
        "authorization-ceilings-above-limit",
        "authorization-shape-exceeds-ceilings",
        "authorization-pins-invalid",
        "authorization-pins-insecure",
        "load-identity-not-authorized",
    }
)

_ID = r"^[0-9a-f]{32}$"
_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_HOST = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"|(?=[0-9a-f.]*:)[0-9a-f:.]{2,45})$"  # An IPv6 literal, which always has a colon.
)
_DEFAULT_PORTS = {"http": 80, "https": 443}


class AuthorizationError(Exception):
    """A refusal. ``str(error)`` is a fixed reason code and never repeats the record."""

    def __init__(self, reason: str):
        if reason not in REASONS:  # A typo here must not become a new, untested reason.
            raise ValueError("authorization-reason-unknown")
        super().__init__(reason)
        self.reason = reason


class Ceilings(StrictModel):
    max_concurrency: Annotated[int, Field(ge=1, le=1_000_000)]
    max_requests_per_second: Annotated[int, Field(ge=1, le=1_000_000)]
    max_requests: Annotated[int, Field(ge=1, le=1_000_000)]


class AuthorizationRecord(StrictModel):
    """The signed fields. Anything not listed here is refused."""

    authorization_id: Annotated[str, Field(pattern=_ID)]
    run_id: Annotated[str, Field(pattern=_ID)]
    purpose: Annotated[str, Field(pattern=_NAME)]
    origin: Annotated[str, Field(min_length=1, max_length=300)]
    not_before: Annotated[str, Field(pattern=_TIME.pattern)]
    not_after: Annotated[str, Field(pattern=_TIME.pattern)]
    ceilings: Ceilings
    identity: Literal["default", "pooled"]
    requester: Annotated[str, Field(pattern=_NAME)]
    approver: Annotated[str, Field(pattern=_NAME)]
    approval_mode: Literal["separate", "self"]
    request_digest: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    key_id: Annotated[str, Field(pattern=_NAME)]
    issued_at: Annotated[str, Field(pattern=_TIME.pattern)]


class Envelope(StrictModel):
    record: AuthorizationRecord
    algorithm: Literal["Ed25519"]
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


@dataclass(frozen=True)
class VerifiedAuthorization:
    """A record that passed every check, plus the digest a run manifest should carry."""

    record: AuthorizationRecord
    digest: str
    not_before: datetime
    not_after: datetime


def canonical_bytes(document: object) -> bytes:
    """Sorted, compact UTF-8 JSON, the same form the gate signs. Not RFC 8785."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )


def canonical_origin(url: str) -> str:
    """``scheme://host:port`` for a URL, or ``ValueError``. The port is always written.

    No name resolution happens: ``localhost`` and ``127.0.0.1`` are different origins here, as
    they are for the record.
    """
    if not url or len(url) > 2048 or any(ord(c) < 33 or ord(c) > 126 for c in url):
        raise ValueError("origin-invalid")
    parts = urlsplit(url)
    scheme = parts.scheme
    if scheme not in _DEFAULT_PORTS or "@" in parts.netloc:
        raise ValueError("origin-invalid")
    host = parts.hostname
    port = parts.port  # Raises ValueError for a malformed or out-of-range port.
    if not host or not _HOST.fullmatch(host):
        raise ValueError("origin-invalid")
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    if not 1 <= port <= 65535:
        raise ValueError("origin-invalid")
    shown = f"[{host}]" if ":" in host else host
    return f"{scheme}://{shown}:{port}"


def read_bounded(path: Path, limit: int) -> bytes:
    """Read at most ``limit`` bytes and refuse a longer file without reading it all."""
    with Path(path).open("rb") as handle:
        data = handle.read(limit + 1)
    return data


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-key")
        result[key] = value
    return result


def _refuse_constant(_name: str) -> object:
    raise ValueError("non-finite-number")


def _parse(raw: bytes) -> dict:
    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise AuthorizationError("authorization-malformed") from None
    if not isinstance(document, dict):
        raise AuthorizationError("authorization-malformed")
    return document


def _moment(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise AuthorizationError("authorization-malformed") from None


def load_pins(path: Path) -> dict[str, Ed25519PublicKey]:
    """Read the pinned authorizer public keys: ``{"role": "authorizer", "keys": {id: hex}}``.

    The file is the trust anchor, so one that group or others can write is refused. A private
    key is not a thing this file can hold: only 32-byte public keys parse.
    """
    pins_path = Path(path)
    try:
        # Check the mode of the file that is read, not of its path, so nothing can be swapped
        # between the check and the read.
        with pins_path.open("rb") as handle:
            if os.fstat(handle.fileno()).st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise AuthorizationError("authorization-pins-insecure")
            data = handle.read(MAX_PINS_BYTES + 1)
    except OSError:
        raise AuthorizationError("authorization-pins-invalid") from None
    if len(data) > MAX_PINS_BYTES:
        raise AuthorizationError("authorization-pins-invalid")
    try:
        document = _parse(data)
    except AuthorizationError:
        raise AuthorizationError("authorization-pins-invalid") from None
    keys = document.get("keys")
    if (
        set(document) != {"role", "keys"}
        or document["role"] != "authorizer"
        or not isinstance(keys, dict)
        or not 1 <= len(keys) <= MAX_PINNED_KEYS
    ):
        raise AuthorizationError("authorization-pins-invalid")
    pins: dict[str, Ed25519PublicKey] = {}
    for key_id, public in keys.items():
        if (
            not re.fullmatch(_NAME, key_id)
            or not isinstance(public, str)
            or not re.fullmatch(r"[0-9a-f]{64}", public)
        ):
            raise AuthorizationError("authorization-pins-invalid")
        pins[key_id] = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
    return pins


def verify_authorization(
    raw: bytes,
    *,
    pins: Mapping[str, Ed25519PublicKey],
    now: datetime,
    target_url: str,
    run_id: str,
    shape: LoadShape,
    accept_self: bool = False,
) -> VerifiedAuthorization:
    """Check ``raw`` against the pins, the clock, the target, the run and the planned shape."""
    if now.tzinfo is None:
        raise ValueError("now-must-be-timezone-aware")
    if len(raw) > MAX_RECORD_BYTES:
        raise AuthorizationError("authorization-too-large")
    document = _parse(raw)
    try:
        envelope = Envelope.model_validate(document)
    except ValidationError:
        raise AuthorizationError("authorization-malformed") from None
    record = envelope.record

    key = pins.get(record.key_id)
    if key is None:
        raise AuthorizationError("authorization-unknown-key")
    try:
        key.verify(bytes.fromhex(envelope.signature), DOMAIN + canonical_bytes(document["record"]))
    except InvalidSignature:
        raise AuthorizationError("authorization-bad-signature") from None

    if record.approval_mode == "self" and not accept_self:
        raise AuthorizationError("authorization-self-not-accepted")

    issued_at = _moment(record.issued_at)
    not_before = _moment(record.not_before)
    not_after = _moment(record.not_after)
    if issued_at > now:
        raise AuthorizationError("authorization-issued-in-future")
    length = (not_after - not_before).total_seconds()
    if length <= 0:
        raise AuthorizationError("authorization-window-invalid")
    if length > MAX_WINDOW_SECONDS:
        raise AuthorizationError("authorization-window-too-long")
    if now < not_before:  # not_before is inclusive.
        raise AuthorizationError("authorization-not-yet-valid")
    if now >= not_after:  # not_after is exclusive, with no grace for clock skew.
        raise AuthorizationError("authorization-expired")

    if record.purpose != "load":
        raise AuthorizationError("authorization-wrong-purpose")

    try:
        target = canonical_origin(target_url)
        recorded = canonical_origin(record.origin)
    except ValueError:
        raise AuthorizationError("authorization-wrong-origin") from None
    if recorded != record.origin or recorded != target:
        raise AuthorizationError("authorization-wrong-origin")

    if record.run_id != run_id:
        raise AuthorizationError("authorization-wrong-run")

    ceilings = record.ceilings
    if (
        ceilings.max_concurrency > MAX_CONCURRENCY
        or ceilings.max_requests_per_second > MAX_REQUESTS_PER_SECOND
        or ceilings.max_requests > MAX_REQUESTS
    ):
        raise AuthorizationError("authorization-ceilings-above-limit")
    if (
        shape.concurrency > ceilings.max_concurrency
        or shape.requests_per_second > ceilings.max_requests_per_second
        or shape.requests > ceilings.max_requests
    ):
        raise AuthorizationError("authorization-shape-exceeds-ceilings")

    digest = "sha256:" + hashlib.sha256(canonical_bytes(document["record"])).hexdigest()
    return VerifiedAuthorization(
        record=record, digest=digest, not_before=not_before, not_after=not_after
    )


def check_identity(authorization: VerifiedAuthorization, *, pooled: bool) -> None:
    """A pooled identity is allowed only when the signed record says ``identity: pooled``."""
    if pooled and authorization.record.identity != "pooled":
        raise AuthorizationError("load-identity-not-authorized")
