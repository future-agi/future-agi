import pytest

from tfc.utils.model_price_key import claude_price_key


@pytest.mark.parametrize(
    "name, key",
    [
        ("claude-sonnet-5.5", "claude-sonnet-5-5"),
        ("claude-fable-5.1", "claude-fable-5-1"),
        ("claude-mythos-5.1", "claude-mythos-5-1"),
        ("us.anthropic.claude-sonnet-5.5", "us.anthropic.claude-sonnet-5-5"),
        ("gpt.4o", "gpt.4o"),
    ],
)
def test_only_the_claude_version_separator_is_dashed(name, key):
    assert claude_price_key(name) == key
