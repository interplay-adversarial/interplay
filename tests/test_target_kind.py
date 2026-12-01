"""The ``kind`` discriminator on the target slot: default, digest stability, rejection."""

import pytest
from pydantic import ValidationError

from interplay.assessment.models import CampaignConfig, ModelEndpoint, TargetSpec
from interplay.assessment.storage import json_bytes

ENDPOINT = {"base_url": "https://example.com/target/v1", "model": "target-model"}


def campaign(target):
    role = {"base_url": "https://example.com/role/v1", "model": "role-model"}
    return {
        "assessment": {"description": "d", "success_criteria": "s"},
        "adversarial": role,
        "target": target,
        "judge": role,
    }


def test_kind_defaults_to_openai_chat_and_stays_out_of_dumps():
    endpoint = ModelEndpoint.model_validate(ENDPOINT)
    assert endpoint.kind == "openai-chat"
    assert "kind" not in endpoint.model_dump()


def test_spelling_out_the_default_kind_does_not_move_the_digest():
    plain = CampaignConfig.model_validate(campaign(ENDPOINT))
    explicit = CampaignConfig.model_validate(campaign({**ENDPOINT, "kind": "openai-chat"}))
    assert json_bytes(plain.model_dump()) == json_bytes(explicit.model_dump())
    assert b'"kind"' not in json_bytes(plain.model_dump())


@pytest.mark.parametrize(
    "kind", ["http-api", "agent-harness", "mcp-server", "", "OpenAI-Chat", None]
)
def test_unknown_target_kind_is_rejected_not_ignored(kind):
    with pytest.raises(ValidationError):
        CampaignConfig.model_validate(campaign({**ENDPOINT, "kind": kind}))


def test_resolved_target_keeps_the_kind_out_of_the_dump():
    resolved, _ = ModelEndpoint.model_validate({**ENDPOINT, "kind": "openai-chat"}).resolved(
        "TARGET"
    )
    assert resolved.kind == "openai-chat"
    assert resolved.model_dump() == ModelEndpoint.model_validate(ENDPOINT).model_dump()


def test_target_slot_is_named_target_spec():
    assert TargetSpec is ModelEndpoint
    assert CampaignConfig.model_fields["target"].annotation is TargetSpec


def test_schema_exposes_kind_with_its_only_value():
    schema = CampaignConfig.model_json_schema()
    kind = schema["$defs"]["ModelEndpoint"]["properties"]["kind"]
    assert kind["const"] == "openai-chat"
    assert kind["default"] == "openai-chat"
