from __future__ import annotations

import pytest

from aworld.models.llm import LLMModel


def _identify(**kwargs):
    # _identify_provider does not touch instance state, so skip __init__.
    model = object.__new__(LLMModel)
    return model._identify_provider(**kwargs)


@pytest.mark.parametrize("model_name", [
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-haiku-4-5-20251001",
    "claude-3-5-sonnet-20241022",
])
def test_claude_model_names_resolve_to_anthropic(model_name):
    assert _identify(model_name=model_name) == "anthropic"


def test_gpt_model_names_still_resolve_to_openai():
    assert _identify(model_name="gpt-4o-mini") == "openai"


def test_explicit_provider_wins_over_claude_model_name():
    assert _identify(provider="openai", model_name="claude-sonnet-4-6") == "openai"
