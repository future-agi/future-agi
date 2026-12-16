class CustomException(Exception):
    def __init__(self, message: str | None = None, extra_info: dict | None = None):
        self.message = message
        self.extra_info = extra_info
        super().__init__(self.message)

    def __str__(self):
        if self.extra_info:
            return f"{self.message} (Extra Info: {self.extra_info})"
        return self.message


class NoFiApiKeyException(CustomException):
    def __init__(self, message: str = "Please set an Fi Client API key."):
        super().__init__(message)


class NoOpenAiApiKeyException(CustomException):
    def __init__(self, message: str = "Please set an Open API key."):
        super().__init__(message)


class MediaNotAccessibleError(ValueError):
    """Raised when a media URL passed as eval input cannot be fetched."""

    def __init__(self, key: str | None = None):
        suffix = f" for '{key}'" if key else ""
        super().__init__(
            f"Media file is not accessible{suffix}. "
            f"The file could not be downloaded — please ensure "
            f"the URL is valid and accessible."
        )


class EvalConfigError(ValueError):
    """Raised when an eval's own configuration cannot run, for example a
    custom eval with no rule prompt. Its message is the backend's own text,
    so callers may show it to users."""


class UpstreamUnavailableError(ValueError):
    """Raised when the model gateway could not be reached for an evaluation
    call: connection error, timeout or gateway 5xx, after the retries. Never
    for a 4xx/auth error or a missing gateway client.

    The request itself was not at fault and may be retried. A ValueError, so
    callers that already catch ValueError keep handling it as before."""


class CodeEvalSetupError(ValueError):
    """Raised when this install cannot run a code eval at all: no code
    executor, or no Node.js for a JavaScript eval. Its message is always one of
    the backend's own texts (sandbox.SETUP_ERROR_MESSAGES), never one an eval
    script returned, so callers may show it to users."""


class CustomCodeEvalPausedError(CodeEvalSetupError):
    """Raised before running custom code while the deployment pauses custom
    code evaluations (CUSTOM_CODE_EVALS_PAUSED). Its message is the backend's
    fixed sentence; nothing reaches the code executor."""

    error_code = "CUSTOM_CODE_EVALS_PAUSED"


CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE = "Custom code evaluation failed in user script."
CODE_EVAL_USER_SCRIPT_SKIP_PUBLIC_MESSAGE = "Custom code evaluation returned no result."
CODE_EVAL_USER_SCRIPT_RETURN_PUBLIC_MESSAGE = (
    "Custom code evaluation returned an unsupported result shape."
)


class CodeEvalUserScriptError(ValueError):
    """Raised when a confirmed user-authored custom-code eval fails in user
    code (compilation, missing entry point, runtime exception, empty/None skip
    return, or unsupported return shape).

    ``fault_category`` is produced by the execution supervisor (never by child
    stdout) and ``public_message`` is always a narrow fixed backend string so
    callers never leak raw script output or payloads.
    """

    def __init__(
        self,
        message: str,
        *,
        fault_category: str = "script",
        language: str | None = None,
        public_message: str = CODE_EVAL_USER_SCRIPT_PUBLIC_MESSAGE,
    ) -> None:
        super().__init__(message)
        self.fault_category = fault_category
        self.language = language
        self.public_message = public_message
