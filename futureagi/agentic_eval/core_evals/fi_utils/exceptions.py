import re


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
    """Raised when the model of an evaluation call gave no answer: connection
    error, timeout or gateway 5xx, after the retries. Never for a 4xx/auth
    error (but see UpstreamWithoutModelError) or a missing gateway client.

    The request itself was not at fault. ``told`` is what a person reads about
    it; the message is for the log only. A ValueError, so callers that already
    catch ValueError keep handling it as before."""

    def __init__(self, message: str = "", *, told: str | None = None):
        super().__init__(message)
        self.told = told or EVAL_MODEL_NOT_ANSWERING


class UpstreamWithoutModelError(UpstreamUnavailableError):
    """Raised when the gateway has no such model, or this installation may not
    use it. No retry helps until somebody sets it up, so it is logged as an
    error."""


class KnowledgeBaseNotReadError(UpstreamUnavailableError):
    """Raised instead of a verdict when an evaluation has a knowledge base and no
    passage of it reached the judge. Nothing is booked for such a run."""

    code = "knowledge_base_not_read"

    def __init__(self, told: str):
        super().__init__("no document of the knowledge base was read", told=told)


# What a person reads when the model of an evaluation gave no answer. Trying
# again is suggested only where it can help.
EVAL_MODEL_NOT_ANSWERING = (
    "The model of this evaluation did not answer or could not be reached, so "
    "there is no result. Try again in a few minutes. If it happens again, select "
    "another model."
)
EVAL_MODEL_AT_ITS_LIMIT = (
    "The rate limit of the judge's model was reached. Wait a moment and run the "
    "evaluation again."
)
NO_DOCUMENT_READ = (
    "This eval has a knowledge base, but no document was read, so there is no verdict."
)
KB_NOT_SEARCHED = (
    "The knowledge base of this evaluation could not be searched, so there is no "
    "result. Try again in a few minutes."
)
KB_WITHOUT_TEXT = (
    "The knowledge base of this evaluation holds no text that can be searched, so "
    "there is no result. Check that its files are completely processed, then run the "
    "evaluation again."
)
# Follows the sentence that says how far a knowledge base has been read in.
KB_RUN_AGAIN = "There is no result yet. Run the evaluation again when it is ready."
PROTECT_TIMED_OUT = (
    "Protect took too long to answer, so there is no result. Try again in a few "
    "minutes."
)
PROTECT_NOT_REACHED = (
    "Protect is not available right now: its model server could not be reached. "
    "Trying again at once will not help; try again when the server is back."
)
PROTECT_NOT_SET_UP = (
    "Protect is not set up on this server. Trying again will not help until an "
    "administrator sets it up."
)


class CodeEvalSetupError(ValueError):
    """Raised when this install cannot run a code eval at all: no code
    executor, no Node.js for a JavaScript eval, or a sandbox that cannot start
    a run on this host. Its message is always one of
    the backend's own texts (sandbox.SETUP_ERROR_MESSAGES, or a subclass's),
    never one an eval script returned, so callers may show it to users."""


class CustomCodeEvalPausedError(CodeEvalSetupError):
    """Raised before running custom code while the deployment pauses custom
    code evaluations (CUSTOM_CODE_EVALS_PAUSED). Its message is the backend's
    fixed sentence; nothing reaches the code executor."""

    error_code = "CUSTOM_CODE_EVALS_PAUSED"


class CodeEvalInternalServiceError(CodeEvalSetupError):
    """Raised before running a code eval whose code calls one of the platform's
    internal services, such as model serving, which the code sandbox cannot
    reach. Its message is the backend's own text naming the built-in eval to
    use instead."""


# What the code sandbox lets a code eval do, said after a policy refusal. Each
# claim is what the executor enforces on a code eval's run (sandbox.py's
# "Sandbox policy refusals" says more):
# - files: futureagi/code-executor/server.py _jail_mounts binds the container's
#   root read only ("-R /") and gives each run its own empty, size-capped tmpfs
#   mounts, gone when the run ends: /tmp and /dev/shm (16 MB each),
#   /sandbox/scripts (64 KB, the run's script bound read only in it) and /proc
#   (4 KB). Writing there works; anywhere else, EROFS.
# - file access: the run is uid 65534 (code-executor/egress_guard.py EVAL_UID)
#   under the default AppArmor profile deploy/apparmor/fa-code-executor;
#   EACCES/EPERM on a path does not say whether it was a read or a write.
# - network: none unless the executor has CODE_EXECUTOR_ALLOW_NETWORK=true.
#   With it, code-executor/egress_guard.py nft_script allows DNS through the
#   container's resolvers and TCP/UDP to public addresses on
#   CODE_EXECUTOR_EGRESS_PORTS (server.py, 80 and 443 by default), and rejects
#   private, local and other non-public destinations. A failed name lookup or
#   an unreachable host read the same, so the runner
#   (code-executor/server.py _network_failure) tells them apart from the error
#   text and the same address policy, and network_failure_message below says
#   which case happened.
# The AppArmor and seccomp profiles (deploy/apparmor, deploy/seccomp) allow TCP
# and UDP sockets and leave ordinary file writes to the mounts above.
# Each is one line of at most 240 characters: the frontend shows a refusal's
# message only then (frontend/src/utils/errorUtils.js getSafeActionErrorMessage).
SANDBOX_POLICY_MESSAGES = {
    "file_write": (
        "This code tried to write a file outside its temporary directories, "
        "which the code sandbox doesn't allow. Code evals can write only in "
        "their own temporary directories, such as /tmp; the rest of the file "
        "system is read-only."
    ),
    "file_access": (
        "This code was denied access to a file. Code evals run as an "
        "unprivileged user that can open only the files it is permitted to, "
        "and can write only in their own temporary directories, such as /tmp."
    ),
    # The plain fallback, for an executor that classified nothing (an older one)
    # and no host; network_failure_message says the case when the executor did.
    "network": (
        "This code's network call failed: its host could not be reached. Code "
        "evals have network access only where this deployment turns it on, and "
        "then reach only public internet addresses on allowed ports (80 and 443 "
        "by default)."
    ),
}


# What the executor's typed classification of a network failure
# (code-executor/server.py NETWORK_FAILURE_KEY) can say. The host comes from the
# eval's own code, so it is cleaned again here, however it arrived.
NETWORK_FAILURE_CASES = ("private", "port", "resolve", "unreachable")
_NETWORK_HOST_MAX_CHARS = 100
_NETWORK_HOST_DROPPED = re.compile(r"[^A-Za-z0-9.:_%\[\]-]")
_NETWORK_BLOCKED = "Blocked by the sandbox's network policy: "
_NETWORK_FAILED = "This code's network call failed: "


def _clean_network_host(host: object) -> str | None:
    if not isinstance(host, str):
        return None
    return _NETWORK_HOST_DROPPED.sub("", host)[:_NETWORK_HOST_MAX_CHARS] or None


def validated_network_failure(failure: object) -> dict | None:
    """The executor's network classification as plain, bounded data, or None
    when it is not one: a known case, a cleaned host or None, a port or None."""
    if not isinstance(failure, dict):
        return None
    case = failure.get("case")
    host = _clean_network_host(failure.get("host"))
    port = failure.get("port")
    if type(port) is not int or not 0 < port < 65536:
        port = None
    if case not in NETWORK_FAILURE_CASES:
        # Without a case the host, when there is one, still says which call.
        return {"case": "unreachable", "host": host, "port": None} if host else None
    return {"case": case, "host": host, "port": port}


def network_failure_message(failure: object) -> str:
    """The one-line sentence for a network failure: which case happened where
    the executor could tell, else SANDBOX_POLICY_MESSAGES["network"]."""
    failure = validated_network_failure(failure)
    if failure is None:
        return SANDBOX_POLICY_MESSAGES["network"]
    case, host, port = failure["case"], failure["host"], failure["port"]
    if case == "private":
        return f"{_NETWORK_BLOCKED}{host or 'the destination'} is a private/internal address."
    if case == "port":
        if port is None:
            return SANDBOX_POLICY_MESSAGES["network"]
        return f"{_NETWORK_BLOCKED}port {port} is not allowed."
    if case == "resolve":
        return f"{_NETWORK_FAILED}{host or 'its host'} could not be resolved."
    if host is None:
        return SANDBOX_POLICY_MESSAGES["network"]
    return f"{_NETWORK_FAILED}{host} could not be reached."


class CodeEvalSandboxPolicyError(ValueError):
    """Raised when a code eval's own code tried something the code sandbox
    does not allow, read from the executor's result
    (sandbox.sandbox_policy_refusal): writing a file outside its temporary
    directories (``kind`` "file_write"), opening a file its user may not
    ("file_access", a read or a write), or a network call that failed or was
    refused ("network"). Retrying cannot help; the code has to change.

    Its message is one of SANDBOX_POLICY_MESSAGES, the backend's own fixed
    sentences, never the code's error text, so callers may show it to users.
    Not a CodeEvalSetupError: the install can run code evals, this eval's
    code is what the sandbox refused."""

    error_code = "sandbox_policy_blocked"

    def __init__(self, kind: str, network_failure: dict | None = None):
        if kind not in SANDBOX_POLICY_MESSAGES:
            raise ValueError(f"Unknown sandbox policy refusal kind: {kind!r}")
        self.kind = kind
        self.message = (
            network_failure_message(network_failure)
            if kind == "network"
            else SANDBOX_POLICY_MESSAGES[kind]
        )
        super().__init__(self.message)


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


class CodeEvalResultError(ValueError):
    """Raised when a code eval returned no usable result (None, the wrong
    type, or a dict without result/score) and it is not a confirmed user
    script fault (CodeEvalUserScriptError covers that). It is not confirmed
    as the user's fault, so it stays behind the generic error boundary: the
    run is recorded and logged as an ERROR and the user sees the generic text."""
