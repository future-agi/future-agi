"""Recognise an evaluation that was refused before anything was sent.

The agent evaluator refuses an input that is over the first-message cap on
its own: no model call is made and nothing is charged. Its error class lives
in the enterprise package, so open code (the SDK, the dataset runner,
simulate) recognises the refusal by its code instead, however callers have
wrapped it on the way out.
"""

INPUT_TOO_LARGE_NOT_SENT = "input_too_large_not_sent"
# Not a refusal: the model call that makes the output to grade failed, so the
# row is not measured either. Unlike a refusal, a retry may succeed.
MODEL_CALL_FAILED = "model_call_failed"


def input_too_large_refusal(error: BaseException | None) -> BaseException | None:
    """The refusal carried by ``error``, or ``None``.

    Looks at the error itself, an error passed as its first argument (the
    SDK's ``StandaloneEvaluationError(e)``), and its ``__cause__`` and
    ``__context__``, following each chain until it ends or repeats.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error] if error is not None else []
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "code", None) == INPUT_TOO_LARGE_NOT_SENT:
            return current
        args = getattr(current, "args", ())
        if args and isinstance(args[0], BaseException):
            pending.append(args[0])
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return None
