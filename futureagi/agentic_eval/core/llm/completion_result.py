class EmptyCompletionError(ValueError):
    def __init__(self, *, from_fallback: bool = False):
        super().__init__("Empty response from model")
        # True when a fallback model replied empty, not the selected judge.
        self.from_fallback = from_fallback


def is_blank(content) -> bool:
    """A reply that is missing, empty or whitespace only carries no verdict."""
    if isinstance(content, str):
        return not content.strip()
    return not content


def require_choice(response, *, allow_tools=False):
    choices = getattr(response, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    if not is_blank(getattr(message, "content", None)) or (
        allow_tools and getattr(message, "tool_calls", None)
    ):
        return choices[0]
    raise EmptyCompletionError()
