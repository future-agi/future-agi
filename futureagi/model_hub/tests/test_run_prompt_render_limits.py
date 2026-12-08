from collections.abc import Iterator

import pytest

from model_hub.views import run_prompt


@pytest.fixture(autouse=True)
def small_render_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_prompt, "_MAX_JINJA_RENDER_CHARS", 8)


def test_string_repetition_accepts_exact_character_limit() -> None:
    assert run_prompt.render_template("{{ word * 4 }}", {"word": "éa"}) == "éa" * 4


@pytest.mark.parametrize(
    "template",
    [
        "{{ (word * 3) | length }}",
        "{{ (3 * word) | length }}",
        "{{ ('abc' * 3) | length }}",
    ],
)
def test_repeated_value_itself_must_fit(template: str) -> None:
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"word": "abc"})


def test_loop_output_stops_at_character_limit() -> None:
    def parts() -> Iterator[str]:
        yield from ("abcd", "efgh", "i")
        pytest.fail("Rendering should stop at the first over-limit chunk.")

    template = "{% for part in parts %}{{ part }}{% endfor %}"
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.render_template(template, {"parts": parts()})

    result = run_prompt.render_template(template, {"parts": ["abcd", "efgh"]})
    assert result == "abcdefgh"


def test_message_render_propagates_character_limit() -> None:
    context = {"word": "abcdefgh"}
    with pytest.raises(run_prompt.PromptRenderLimitError):
        run_prompt.process_text_with_media("{{ word }}!", {}, context, 0, None)
