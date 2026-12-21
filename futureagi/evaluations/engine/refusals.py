"""Recognise an evaluation that was refused before anything was sent.

The agent evaluator refuses an input that is over the first-message cap on
its own: no model call is made and nothing is charged. Its error class lives
in the enterprise package, so open code (the SDK, the dataset runner,
simulate) recognises the refusal by that enterprise class's module and name,
however callers have wrapped it on the way out.
"""

INPUT_TOO_LARGE_NOT_SENT = "input_too_large_not_sent"
# Not a refusal: the model call that makes the output to grade failed, so the
# row is not measured either. Unlike a refusal, a retry may succeed.
MODEL_CALL_FAILED = "model_call_failed"

_REFUSAL_CLASS = ("ee.evals.llm.agent_evaluator.evaluator", "InputTooLargeNotSent")


def _is_refusal_class(error: BaseException) -> bool:
    """Whether ``error`` is the agent evaluator's own refusal, not just coded.

    Its text is fixed by that class, so it is safe to show as it is. An error
    from anywhere else that happens to carry the code is an ordinary failure.
    """
    return any(
        (cls.__module__, cls.__name__) == _REFUSAL_CLASS for cls in type(error).__mro__
    )


def input_too_large_refusal(error: BaseException | None) -> BaseException | None:
    """The refusal carried by ``error``, or ``None``.

    Looks at the error itself, an error passed as its first argument (the
    SDK's ``StandaloneEvaluationError(e)``), and its explicit ``__cause__``
    chain until it ends or repeats. Implicit ``__context__`` links are not
    followed so an unrelated error raised while handling a refusal is not
    misclassified as the refusal.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error] if error is not None else []
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if _is_refusal_class(current):
            return current
        args = getattr(current, "args", ())
        if args and isinstance(args[0], BaseException):
            pending.append(args[0])
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return None
