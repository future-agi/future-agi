class EmptyCompletionError(ValueError):
    def __init__(self):
        super().__init__("Empty response from model")


def require_choice(response, *, allow_tools=False):
    choices = getattr(response, "choices", None) or []
    message = getattr(choices[0], "message", None) if choices else None
    if getattr(message, "content", None) or (
        allow_tools and getattr(message, "tool_calls", None)
    ):
        return choices[0]
    raise EmptyCompletionError()
