"""Bounded, fail-closed parsing of JSON or YAML configuration documents.

YAML is an authoring format. Everything downstream (validation, digests, provenance)
sees the same plain JSON data model, so a document means the same thing whichever
syntax carried it. The parser accepts no feature that makes a document mean something
other than what it shows: no anchors, aliases or merge keys, no duplicate keys, no
non-string keys, no implicit timestamps, no non-finite numbers and no second document.

Errors carry a fixed reason and never echo document content, which can hold
operator-private values.
"""

import json

import yaml

DOCUMENT_INVALID = "config-document-invalid"
YAML_SUFFIXES = frozenset({".yaml", ".yml"})
_TIMESTAMP = "tag:yaml.org,2002:timestamp"


def _invalid():
    return ValueError(DOCUMENT_INVALID)


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader without aliasing, duplicate keys or implicit timestamps."""

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise _invalid()
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise _invalid()
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, str) or key == "<<" or key in seen:
                raise _invalid()
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


# A copy, not a mutation: yaml.SafeLoader's resolver table is shared class state.
_StrictLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != _TIMESTAMP]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _json_pairs(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise _invalid()
    return dict(pairs)


def _json_constant(_name):
    raise _invalid()


def parse_document(data, *, suffix=""):
    """Parse UTF-8 bytes as one JSON or YAML mapping.

    ``.yaml`` and ``.yml`` select YAML. Any other suffix, including none, is JSON, so
    files that were valid before YAML support keep working under any name.
    """
    try:
        text = data.decode("utf-8")
        if suffix.lower() in YAML_SUFFIXES:
            value = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - strict SafeLoader subclass
            # Rejects non-finite floats and anything outside the JSON data model.
            json.dumps(value, allow_nan=False)
        else:
            value = json.loads(text, object_pairs_hook=_json_pairs, parse_constant=_json_constant)
    except Exception:
        # Parser and decoder messages quote document content; none of it is kept.
        raise _invalid() from None
    if not isinstance(value, dict):
        raise _invalid()
    return value
