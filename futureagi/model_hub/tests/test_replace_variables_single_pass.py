"""Regression tests for single-pass and spaced placeholder rendering in replace_variables."""

from __future__ import annotations

from model_hub.views.prompt_template import replace_variables


def test_replace_variables_preserves_literal_braces_in_values():
    messages = [{"role": "user", "content": "First: {{first}} | Second: {{second}}"}]
    result = replace_variables(
        messages,
        {"first": "literal {{second}} value", "second": "EXPANDED"},
        model_name="gpt-4o",
    )
    assert result == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "First: literal {{second}} value | Second: EXPANDED",
                }
            ],
        }
    ]


def test_replace_variables_supports_spaced_and_padded_placeholder_names():
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Hello {{User Name}}, order {{ Order ID }} is {{status}} ({{missing}}).",
                }
            ],
        }
    ]
    result = replace_variables(
        messages,
        {"User Name": "Alice", "Order ID": "ORD-42", "status": "shipped"},
        model_name="gpt-4o",
    )
    assert result == [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "Hello Alice, order ORD-42 is shipped ({{missing}}).",
                }
            ],
        }
    ]


def test_replace_variables_jinja_mode_supports_spaced_names_and_literal_braces():
    messages = [{"role": "user", "content": "{{User Name}}: {{Payload}}"}]
    result = replace_variables(
        messages,
        {"User Name": "Bob", "Payload": "{{not_a_template}}"},
        model_name="gpt-4o",
        template_format="jinja",
    )
    assert result == [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Bob: {{not_a_template}}"}],
        }
    ]
