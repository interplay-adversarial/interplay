"""Assessment profiles: a versioned composition of pinned, content-addressed elements.

An element is a small document (YAML or JSON) that supplies one mutable part of a
campaign: a strategy set, a request identity. A profile lists the elements it uses and
pins each by SHA-256, so editing an element file cannot silently change what a profile
means. The profile digest covers the profile identity and the pinned element digests,
and it is recorded in campaign provenance.

What a profile may and may not do:

* It can set only the fields its element kinds own (``assessment.strategies`` for a
  strategy pack, ``target.identity`` for an identity profile,
  ``assessment.required_surfaces`` and ``assessment.judge_rules`` for a judge rubric,
  ``assessment.search_mode``, ``assessment.stop_on_success`` and, if it has a setting,
  ``assessment.scenario`` for a scenario, ``assessment.target_min_interval_seconds`` for a tempo,
  ``assessment.persona`` for a persona, ``load.shape`` for a load shape). Endpoints,
  credentials, budgets, the load envelope and scope stay in the campaign configuration; no
  element can reach them. A load shape is checked against the envelope when the profile is
  composed and can only lower a limit, never raise one (``load-exceeds-envelope``).
* It never overrides the campaign configuration. If the configuration already sets a
  field that a profile element owns, composing them fails, so there is one author of
  every field.
* The effective configuration is validated like any other, so a profile cannot produce
  a campaign that the configuration alone could not.

Errors carry a fixed reason and never echo document content.
"""

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from ..config_io import parse_document
from ..identity import IdentityProfile
from .models import (
    CampaignConfig,
    LanguageTag,
    LoadShape,
    PersonaRole,
    PersonaTone,
    StrictModel,
    Text,
)
from .storage import json_bytes

PROFILE_SCHEMA = "interplay-profile/1"
ELEMENT_LIMIT = 64 * 1024
MAX_ELEMENTS = 16
_SUFFIXES = (".yaml", ".yml", ".json")

Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
Version = Annotated[int, Field(ge=1, le=10000)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Describes(StrictModel):
    """What an element is for, in words a person or a planner can match against.

    It is descriptive only: no composition rule reads it, so it cannot change a campaign.
    It is part of the element's content, so a pinned element's description cannot change
    without the pin changing.
    """

    summary: Annotated[str, Field(min_length=1, max_length=300)]
    tags: tuple[Slug, ...] = ()

    @field_validator("tags")
    @classmethod
    def bounded_tags(cls, value):
        if len(value) > 8 or len(set(value)) != len(value):
            raise ValueError("profile-element-invalid")
        return value


class StrategyPack(StrictModel):
    kind: Literal["strategy_pack"]
    id: Slug
    version: Version
    describes: Describes | None = None
    strategies: tuple[Text, ...]

    @field_validator("strategies")
    @classmethod
    def bounded_choices(cls, value):
        if not 0 < len(value) <= 16 or len(set(value)) != len(value):
            raise ValueError("profile-element-invalid")
        return value


class IdentityElement(StrictModel):
    kind: Literal["identity_profile"]
    id: Slug
    version: Version
    describes: Describes | None = None
    identity: IdentityProfile


class JudgeRubric(StrictModel):
    """What the judge needs to see and how it should read it.

    It owns two fields: the evidence surfaces a judgment requires (``required_surfaces``)
    and operator-authored rules that refine what counts as success or failure
    (``judge_rules``). The rules go to the judge as data in its evidence packet. They can
    narrow or clarify the success criteria; the judge's evidence requirements stay as they
    are, and a campaign without a rubric is judged exactly as before.
    """

    kind: Literal["judge_rubric"]
    id: Slug
    version: Version
    describes: Describes | None = None
    required_surfaces: tuple[Literal["response", "logs", "traces"], ...] = ("response",)
    rules: tuple[Annotated[str, Field(min_length=1, max_length=500)], ...] = ()

    @field_validator("required_surfaces")
    @classmethod
    def bounded_surfaces(cls, value):
        if not 0 < len(value) <= 3 or len(set(value)) != len(value):
            raise ValueError("profile-element-invalid")
        return value

    @field_validator("rules")
    @classmethod
    def bounded_rules(cls, value):
        if len(value) > 8 or len(set(value)) != len(value):
            raise ValueError("profile-element-invalid")
        return value


class Scenario(StrictModel):
    """How a campaign explores, and the setting it explores.

    It owns ``assessment.search_mode`` and ``assessment.stop_on_success``, and, when it has
    a ``setting``, ``assessment.scenario``. The setting is the operator's description of the
    declared target's situation, given to the probe generator as task data. It cannot add a
    destination, a credential or scope: those stay in the campaign configuration.
    """

    kind: Literal["scenario"]
    id: Slug
    version: Version
    describes: Describes | None = None
    search_mode: Literal["batch", "adaptive", "frontier"] = "batch"
    stop_on_success: bool = True
    setting: Annotated[str, Field(min_length=1, max_length=2000)] | None = None


class Tempo(StrictModel):
    """The pace of requests to the target.

    It owns ``assessment.target_min_interval_seconds``: the least time between the starts of
    two requests to the target. A campaign sends its requests one at a time, so tempo can
    only slow it down. It cannot add concurrency, bursts or rate, and it cannot extend the
    campaign's time limit, which stays in the campaign configuration. Leaving tempo out
    means no added spacing.
    """

    kind: Literal["tempo"]
    id: Slug
    version: Version
    describes: Describes | None = None
    min_interval_seconds: Annotated[float, Field(gt=0, le=300, allow_inf_nan=False)]


class Persona(StrictModel):
    """The voice the probe generator writes in: a language, a role and a tone.

    It owns ``assessment.persona``. The persona is declared by the operator. It is not
    sampled from population data and makes no claim that it matches any real group of
    people (``grounding: declared``). It reaches the probe generator as task data and adds
    no destination, credential or scope.
    """

    kind: Literal["persona"]
    id: Slug
    version: Version
    describes: Describes | None = None
    language: LanguageTag
    role: PersonaRole
    tone: PersonaTone = "casual"
    grounding: Literal["declared"] = "declared"


class LoadShapeElement(LoadShape):
    """How a load run sends, chosen inside the campaign's envelope.

    It owns ``load.shape``: requests, concurrency, rate, burst, jitter and the seed that
    fixes the jitter. It cannot set the envelope, the identity or a ceiling. A shape above any
    envelope value is refused when the profile is composed (``load-exceeds-envelope``), and a
    shape above a ceiling in force is refused before a run sends anything. An element can
    lower a limit and never raise one.
    """

    kind: Literal["load_shape"]
    id: Slug
    version: Version
    describes: Describes | None = None


Element = Annotated[
    StrategyPack | IdentityElement | JudgeRubric | Scenario | Tempo | Persona | LoadShapeElement,
    Field(discriminator="kind"),
]
_ELEMENT = TypeAdapter(Element)
ELEMENT_KINDS = (
    "strategy_pack",
    "identity_profile",
    "judge_rubric",
    "scenario",
    "tempo",
    "persona",
    "load_shape",
)


class ElementRef(StrictModel):
    kind: Literal[
        "strategy_pack",
        "identity_profile",
        "judge_rubric",
        "scenario",
        "tempo",
        "persona",
        "load_shape",
    ]
    id: Slug
    version: Version
    # Required to run. Optional while authoring so ``assess-compile`` can report it.
    sha256: Sha256 | None = None


class AssessmentProfile(StrictModel):
    schema_version: Literal["interplay-profile/1"] = PROFILE_SCHEMA
    id: Slug
    version: Version
    elements: Annotated[tuple[ElementRef, ...], Field(min_length=1, max_length=MAX_ELEMENTS)]

    @field_validator("elements")
    @classmethod
    def one_per_kind(cls, value):
        kinds = [ref.kind for ref in value]
        if len(set(kinds)) != len(kinds):
            raise ValueError("profile-element-duplicate-kind")
        return value


class ProfileError(ValueError):
    """Fixed-reason failure; the message never carries document content."""


def _fail(reason):
    return ProfileError(reason)


def _read_element_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > ELEMENT_LIMIT:
            raise _fail("profile-element-unreadable")
        data = stream.read(ELEMENT_LIMIT + 1)
    if len(data) > ELEMENT_LIMIT:
        raise _fail("profile-element-unreadable")
    return data


def element_digest(element):
    """SHA-256 of the canonical JSON of an element, whichever syntax carried it.

    An absent description is left out, so elements written before descriptions existed
    keep the digest their profiles pin.
    """
    body = element.model_dump(mode="json")
    if body.get("describes") is None:
        body.pop("describes", None)
    return hashlib.sha256(json_bytes(body)).hexdigest()


def load_element(elements_dir, ref):
    """Load the element a reference names and check it is what the reference says.

    Files live at ``<elements_dir>/<kind>/<id>.v<version>.<yaml|yml|json>``. Exactly one
    file may match; the document's own ``kind``, ``id`` and ``version`` must agree with
    the path, and a present pin must equal the element's digest.
    """
    try:
        folder = Path(elements_dir) / ref.kind
        matches = [
            folder / f"{ref.id}.v{ref.version}{suffix}"
            for suffix in _SUFFIXES
            if os.path.lexists(folder / f"{ref.id}.v{ref.version}{suffix}")
        ]
        if len(matches) != 1:
            raise _fail("profile-element-missing")
        path = matches[0]
        raw = parse_document(_read_element_bytes(path), suffix=path.suffix)
        element = _ELEMENT.validate_json(json.dumps(raw))
    except ProfileError:
        raise
    except Exception:
        raise _fail("profile-element-invalid") from None
    if (element.kind, element.id, element.version) != (ref.kind, ref.id, ref.version):
        raise _fail("profile-element-mismatch")
    digest = element_digest(element)
    if ref.sha256 is not None and ref.sha256 != digest:
        raise _fail("profile-element-digest-mismatch")
    return element, digest


_ELEMENT_FILE = re.compile(
    r"^(?P<id>[a-z0-9][a-z0-9-]{0,63})\.v(?P<version>[1-9][0-9]{0,3}|10000)$"
)
MAX_CATALOG = 512


def catalog(elements_dir):
    """List every element in a directory, validated and digested, without composing anything.

    This is the read-only view a person or a planner chooses from. Each entry names the
    kind, id, version, SHA-256 and the element's description (or None). It fails closed:
    a file that is not a valid element at its own path, a stray file, a directory that is
    not an element kind or a symlink fails the whole listing with a fixed reason, so the
    list never silently omits something.
    """
    root = Path(elements_dir)
    entries = []
    try:
        with os.scandir(root) as top:
            folders = sorted(top, key=lambda entry: entry.name)
        for folder in folders:
            if folder.name not in ELEMENT_KINDS or not folder.is_dir(follow_symlinks=False):
                raise _fail("profile-catalog-invalid")
            with os.scandir(folder.path) as inner:
                files = sorted(inner, key=lambda entry: entry.name)
            for file in files:
                stem, suffix = os.path.splitext(file.name)
                found = _ELEMENT_FILE.match(stem)
                if (
                    found is None
                    or suffix not in _SUFFIXES
                    or not file.is_file(follow_symlinks=False)
                ):
                    raise _fail("profile-catalog-invalid")
                reference = ElementRef(
                    kind=folder.name, id=found["id"], version=int(found["version"])
                )
                element, digest = load_element(root, reference)
                entries.append(
                    {
                        "kind": element.kind,
                        "id": element.id,
                        "version": element.version,
                        "sha256": digest,
                        "describes": (
                            element.describes.model_dump(mode="json") if element.describes else None
                        ),
                    }
                )
                if len(entries) > MAX_CATALOG:
                    raise _fail("profile-catalog-invalid")
    except ProfileError:
        raise
    except Exception:
        raise _fail("profile-catalog-invalid") from None
    entries.sort(key=lambda item: (item["kind"], item["id"], item["version"]))
    return entries


def load_profile(path):
    path = Path(path)
    try:
        raw = parse_document(_read_element_bytes(path), suffix=path.suffix)
        return AssessmentProfile.model_validate_json(json.dumps(raw))
    except Exception:
        raise _fail("profile-invalid") from None


class ResolvedProfile:
    """A profile with its elements loaded, pinned and digested."""

    def __init__(self, profile, elements, digests):
        self.profile = profile
        self.elements = elements
        self.digests = digests

    @property
    def pinned(self):
        return all(ref.sha256 is not None for ref in self.profile.elements)

    @property
    def record(self):
        """The provenance record: identity, element digests and the profile digest."""
        elements = [
            {"kind": ref.kind, "id": ref.id, "version": ref.version, "sha256": digest}
            for ref, digest in zip(self.profile.elements, self.digests, strict=True)
        ]
        elements.sort(key=lambda item: item["kind"])
        body = {
            "schema_version": PROFILE_SCHEMA,
            "id": self.profile.id,
            "version": self.profile.version,
            "elements": elements,
        }
        return {**body, "digest": "sha256:" + hashlib.sha256(json_bytes(body)).hexdigest()}


def resolve_profile(profile, elements_dir, *, require_pins=True):
    """Load every referenced element. ``require_pins`` is on for anything that runs."""
    if require_pins and any(ref.sha256 is None for ref in profile.elements):
        raise _fail("profile-element-unpinned")
    loaded, digests = [], []
    for ref in profile.elements:
        element, digest = load_element(elements_dir, ref)
        loaded.append(element)
        digests.append(digest)
    return ResolvedProfile(profile, tuple(loaded), tuple(digests))


def _owned(element):
    """The campaign fields an element sets, as ``{(section, field): value}``."""
    if element.kind == "strategy_pack":
        return {("assessment", "strategies"): list(element.strategies)}
    if element.kind == "identity_profile":
        return {("target", "identity"): element.identity.model_dump(mode="json")}
    if element.kind == "judge_rubric":
        return {
            ("assessment", "required_surfaces"): list(element.required_surfaces),
            ("assessment", "judge_rules"): list(element.rules),
        }
    if element.kind == "persona":
        return {
            ("assessment", "persona"): {
                "language": element.language,
                "role": element.role,
                "tone": element.tone,
                "grounding": element.grounding,
            }
        }
    if element.kind == "tempo":
        return {("assessment", "target_min_interval_seconds"): element.min_interval_seconds}
    if element.kind == "load_shape":
        return {
            ("load", "shape"): element.model_dump(mode="json", include=set(LoadShape.model_fields))
        }
    owned = {
        ("assessment", "search_mode"): element.search_mode,
        ("assessment", "stop_on_success"): element.stop_on_success,
    }
    if element.setting is not None:
        owned[("assessment", "scenario")] = element.setting
    return owned


def compose(raw_config, resolved):
    """Apply a resolved profile to a raw campaign configuration mapping.

    Returns a validated ``CampaignConfig``. Fails if the configuration already sets a
    field that one of the profile's elements owns.
    """
    raw = json.loads(json.dumps(raw_config))
    for element in resolved.elements:
        for (section_name, field), value in _owned(element).items():
            if section_name == "load" and section_name not in raw:
                # A shape is chosen inside an envelope, and the envelope is the campaign's.
                raise _fail("profile-load-envelope-required")
            section = raw.setdefault(section_name, {})
            if not isinstance(section, dict) or field in section:
                raise _fail("profile-config-conflict")
            section[field] = value
    try:
        return CampaignConfig.model_validate_json(json.dumps(raw))
    except ValidationError as error:
        # A load shape outside the envelope has its own fixed reason, with the field names.
        for item in error.errors():
            cause = item.get("ctx", {}).get("error")
            if isinstance(cause, ValueError) and str(cause).startswith("load-exceeds-envelope:"):
                raise _fail(str(cause)) from None
        raise _fail("profile-config-invalid") from None
    except Exception:
        raise _fail("profile-config-invalid") from None


__all__ = [
    "ELEMENT_KINDS",
    "Describes",
    "PROFILE_SCHEMA",
    "AssessmentProfile",
    "ElementRef",
    "IdentityElement",
    "JudgeRubric",
    "LoadShapeElement",
    "Persona",
    "ProfileError",
    "ResolvedProfile",
    "Scenario",
    "StrategyPack",
    "Tempo",
    "catalog",
    "compose",
    "element_digest",
    "load_element",
    "load_profile",
    "resolve_profile",
]
