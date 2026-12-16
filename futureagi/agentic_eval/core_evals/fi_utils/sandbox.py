"""
Production-grade sandboxed code execution.

Multi-layer defense for executing untrusted user code:

Layer 1: RestrictedPython v8+ (AST-level restrictions for Python)
Layer 2: Subprocess isolation — code runs in a forked child process
Layer 3: OS-level limits — rlimits for CPU, memory, file size, processes
Layer 4: Minimal environment — no env vars, restricted PATH, no network indicators
Layer 5: Timeout enforcement — hard kill after deadline

For JavaScript: subprocess with Node.js --experimental-permission flag
(blocks fs, network, child_process at V8 engine level)

Architecture:
  Parent (API server) → fork subprocess → apply rlimits → exec sandbox → return JSON result

The sandboxed process communicates results via stdout JSON.
If it crashes, times out, or produces invalid output, the parent returns an error.
"""

import errno
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import urllib.error
import urllib.request

import structlog

from agentic_eval.core_evals.fi_utils.exceptions import validated_network_failure

logger = structlog.get_logger(__name__)

# Code executor service URL (nsjail-based sandbox container)
CODE_EXECUTOR_URL = os.environ.get("CODE_EXECUTOR_URL", "http://code-executor:8060")
# The executor runs nothing without this bearer token (code-executor/server.py).
CODE_EXECUTOR_TOKEN_ENV = "CODE_EXECUTOR_API_TOKEN"
CODE_EXECUTOR_API_TOKEN_ENV = CODE_EXECUTOR_TOKEN_ENV
EXECUTOR_TOKEN_INVALID_MESSAGE = (
    "Code executor refused the request: CODE_EXECUTOR_API_TOKEN is missing "
    "here or differs from the code executor's. Set the same value for the "
    "backend, the workers and code-executor, then restart them."
)
EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE = (
    "Code executor refused the request: CODE_EXECUTOR_API_TOKEN is not set on "
    "the code executor, so it runs nothing. Set the same value for the "
    "backend, the workers and code-executor (./bin/install writes one), then "
    "restart them."
)


# Connection errors that mean the executor was never reached.
_UNREACHABLE_ERRNOS = frozenset(
    {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH}
)

# Setup errors: this install cannot run the eval at all, and the message says
# so. Most are returned with "setup_error": True, but custom_code_eval goes by
# these exact texts only: the executor returns an eval script's own result as
# is, so the script could set that flag on any text.
EXECUTOR_UNAVAILABLE_MESSAGE = (
    "Code executor unavailable: the code-executor service could not be reached"
)
# code-executor/server.py's NO_NODE_MESSAGE, word for word
# (tests/test_default_install_packaging.py compares the two).
EXECUTOR_NO_NODE_MESSAGE = (
    "JavaScript evals need Node.js, which this sandbox does not have. The "
    "code-executor service runs JavaScript as well as Python: point "
    "CODE_EXECUTOR_URL at it (in Standalone, remove CODE_EXECUTOR_URL from "
    ".env so the app uses code-executor, then run docker compose up -d)."
)
# code-executor/server.py's SANDBOX_UNAVAILABLE_MESSAGE, word for word
# (model_hub/tests/test_code_eval_setup_error.py compares the two): nsjail
# cannot build a run's jail on this host, so no code eval runs there.
EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE = (
    "The code sandbox could not start a run on this host: nsjail could not "
    "create the run's isolated environment (its Linux namespaces). See "
    "INSTALLATION.md, Code evals and the sandbox."
)
# code-executor/server.py's REMAP_CAUSE and RESTRICT_CAUSE, word for word (the
# same test compares them): the host setting that stops the jail, when the
# executor can see it. Docker's userns-remap, or the restriction of
# unprivileged user namespaces without the fa-code-executor AppArmor profile.
EXECUTOR_SANDBOX_REMAP_CAUSE = (
    "Docker on this host runs with userns-remap, which puts every container "
    "inside a remapped user namespace, and code evaluations do not run there."
)
EXECUTOR_SANDBOX_RESTRICT_CAUSE = (
    "This host restricts unprivileged user namespaces "
    "(kernel.apparmor_restrict_unprivileged_userns=1, the default on Ubuntu "
    "23.10 and later): load the fa-code-executor AppArmor profile on the Docker "
    "host and set CODE_EXECUTOR_APPARMOR_PROFILE=fa-code-executor."
)


def _executor_sandbox_sentence(cause: str) -> str:
    """The sentence as code-executor/server.py's _sandbox_unavailable() builds
    it with the host cause it can see."""
    return (
        "The code sandbox could not start a run on this host: nsjail could not "
        f"create the run's isolated environment (its Linux namespaces). {cause} "
        "See INSTALLATION.md, Code evals and the sandbox."
    )


EXECUTOR_SANDBOX_REMAP_MESSAGE = _executor_sandbox_sentence(
    EXECUTOR_SANDBOX_REMAP_CAUSE
)
EXECUTOR_SANDBOX_RESTRICT_MESSAGE = _executor_sandbox_sentence(
    EXECUTOR_SANDBOX_RESTRICT_CAUSE
)
# The local JavaScript runner's (CODE_EXECUTOR_LOCAL_FALLBACK) without Node.js.
LOCAL_NO_NODE_MESSAGE = "Node.js is not available for JavaScript execution"

SETUP_ERROR_MESSAGES = frozenset(
    {
        EXECUTOR_UNAVAILABLE_MESSAGE,
        EXECUTOR_NO_NODE_MESSAGE,
        EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE,
        EXECUTOR_SANDBOX_REMAP_MESSAGE,
        EXECUTOR_SANDBOX_RESTRICT_MESSAGE,
        LOCAL_NO_NODE_MESSAGE,
        EXECUTOR_TOKEN_INVALID_MESSAGE,
        EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE,
    }
)

# ---------------------------------------------------------------------------
# Sandbox policy refusals
# ---------------------------------------------------------------------------
# What the code sandbox enforces on a code eval (custom_code_eval sends no
# "network", so it runs with code-executor/server.py's default, "egress"):
# - files: nsjail binds the container's root read only and gives the run its
#   own empty, size-capped tmpfs mounts (server.py _jail_mounts): /tmp and
#   /dev/shm (16 MB each), /sandbox/scripts (64 KB, the run's script bound
#   read only in it) and /proc (4 KB), so a write anywhere else fails with
#   EROFS;
# - file permissions: the run is the unprivileged uid 65534 (egress_guard.py
#   EVAL_UID), under the default AppArmor profile
#   deploy/apparmor/fa-code-executor (the fa-code-executor-relaxed opt-out
#   leaves the executor unconfined), so opening a file that uid may not open
#   fails with EACCES or EPERM, for a read as for a write; the error text does
#   not say which, so it is "file_access", never "file_write";
# - network: egress_guard.py nft_script allows name resolution through the
#   container's resolvers and connections to public addresses on
#   CODE_EXECUTOR_EGRESS_PORTS (80 and 443 by default) and rejects private,
#   local and other non-public destinations; its seccomp filter refuses
#   non-IP sockets.
# The executor has no typed field for a refusal: it returns the error the code
# raised, after one of these prefixes (code-executor/server.py's Python and
# JavaScript runners). Only such a result is classified, so the executor's own
# failures (timeouts, no output, an unusable answer) and this client's (an
# unreachable executor) never are. exceptions.SANDBOX_POLICY_MESSAGES says what
# each kind means.
SANDBOX_POLICY_FILE_WRITE = "file_write"
SANDBOX_POLICY_FILE_ACCESS = "file_access"
SANDBOX_POLICY_NETWORK = "network"
_CODE_ERROR_PREFIXES = ("Runtime error: ", "Compilation error: ")
# Only the start of the text is read.
_POLICY_DETAIL_CHARS = 2000
# Read first: a network error can quote a host or URL, which the file patterns
# would otherwise take for a path.
_NETWORK_REFUSAL = re.compile(
    # Name resolution (socket.gaierror EAI_AGAIN, EAI_NONAME, EAI_FAIL).
    r"Temporary failure in name resolution"
    r"|Name or service not known"
    r"|Non-recoverable failure in name resolution"
    # ENETUNREACH on connect.
    r"|Network is unreachable"
    # ECONNREFUSED or EHOSTUNREACH on connect: the egress rules reject a
    # private or local destination, or a port they do not allow. Python's
    # OSError text, with its errno, as urllib, urllib3 and asyncio word it.
    r"|\[Errno \d+\] (?:Connection refused|No route to host|Connect call failed)"
    # A proxy that refused the CONNECT (http.client; requests' ProxyError).
    r"|Tunnel connection failed: \d{3}"
    r"|Unable to connect to proxy"
    # EPERM or EACCES on connect, as urllib and urllib3 word it.
    r"|(?:urlopen error|Failed to establish a new connection)[^\n]*?"
    r"(?:Operation not permitted|Permission denied)"
    # Node.js.
    r"|\bgetaddrinfo (?:EAI_AGAIN|EAI_FAIL|EAI_NONAME|ENOTFOUND)\b"
    r"|\bconnect (?:ENETUNREACH|ECONNREFUSED|EHOSTUNREACH|EACCES|EPERM)\b"
)
# EROFS is only ever a write: the file system is read only.
_FILE_WRITE_REFUSAL = re.compile(r"Read-only file system|\bEROFS\b")
_FILE_ACCESS_REFUSAL = re.compile(
    # EPERM or EACCES on a path: Python's OSError text names the file.
    r"(?:Permission denied|Operation not permitted): '"
    # Node.js fs errors: "EACCES: permission denied, open '/x'".
    r"|\bE(?:ACCES|PERM): [^,\n]*, \w+ '"
)


# The key under which this client types what the code sandbox refused on an
# executor answer (_typed_policy_refusal): one of the kinds above, or None.
# An executor answer carries an eval script's own result as is, so the key is
# removed from every answer first: only this module ever sets it.
SANDBOX_POLICY_KEY = "sandbox_policy"
# The executor's own typed field: which network failure (private address, port,
# unresolved host, unreachable host) the run hit. Kept only as validated above.
NETWORK_FAILURE_KEY = "network_failure"
_SANDBOX_POLICY_KINDS = frozenset(
    {SANDBOX_POLICY_FILE_WRITE, SANDBOX_POLICY_FILE_ACCESS, SANDBOX_POLICY_NETWORK}
)


def _typed_policy_refusal(result: dict) -> dict:
    """``result``, an executor answer, with SANDBOX_POLICY_KEY set by this
    client: the kind of refusal its error shows for an error answer (None when
    none), and no key on any other answer. Whatever the answer typed itself is
    dropped."""
    result.pop(SANDBOX_POLICY_KEY, None)
    claimed = result.pop(NETWORK_FAILURE_KEY, None)
    if result.get("status") == "error":
        result[SANDBOX_POLICY_KEY] = _policy_refusal_in_error(result)
        if result[SANDBOX_POLICY_KEY] == SANDBOX_POLICY_NETWORK:
            # The runner's classification of a network failure
            # (code-executor/server.py), kept only on a network refusal and only
            # as validated, cleaned data. An executor that predates it sends none.
            failure = validated_network_failure(claimed)
            if failure is not None:
                result[NETWORK_FAILURE_KEY] = failure
    return result


def sandbox_network_failure(result: object) -> dict | None:
    """The runner's classification of a network failure on an executor answer
    this client typed, or None."""
    if not isinstance(result, dict):
        return None
    return validated_network_failure(result.get(NETWORK_FAILURE_KEY))


def sandbox_policy_refusal(result: object) -> str | None:
    """What the code sandbox refused, from an executor result: "file_write",
    "file_access", "network", or None when the result is not such a refusal.

    An answer this client relayed carries the kind it typed
    (SANDBOX_POLICY_KEY), which is used as is; a result that did not pass
    through it (one built by a caller) is read the same way the client reads
    an answer.
    """
    if not isinstance(result, dict) or result.get("status") != "error":
        return None
    if SANDBOX_POLICY_KEY in result:
        kind = result[SANDBOX_POLICY_KEY]
        return kind if kind in _SANDBOX_POLICY_KINDS else None
    return _policy_refusal_in_error(result)


def _policy_refusal_in_error(result: dict) -> str | None:
    """The kind of refusal an error result's text shows, or None.

    Read from the error the eval's code raised as the executor returns it,
    never from timing: a read-only file system is a blocked file write;
    EPERM/EACCES on a path is a denied file access, read or write (the text
    does not say which); a failed name resolution, an unreachable network or
    host, a refused connection (ECONNREFUSED), a proxy that refused the
    CONNECT, or EPERM/EACCES on a connection is a failed or refused network
    call. The caller says so with a fixed sentence; nothing of the error text
    reaches users.
    """
    data = result.get("data")
    if not isinstance(data, str) or not data.startswith(_CODE_ERROR_PREFIXES):
        return None
    detail = data[:_POLICY_DETAIL_CHARS]
    if _NETWORK_REFUSAL.search(detail):
        return SANDBOX_POLICY_NETWORK
    if _FILE_WRITE_REFUSAL.search(detail):
        return SANDBOX_POLICY_FILE_WRITE
    if _FILE_ACCESS_REFUSAL.search(detail):
        return SANDBOX_POLICY_FILE_ACCESS
    return None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT_SECONDS = 30
MAX_MEMORY_BYTES = (
    1024 * 1024 * 1024
)  # 1 GB virtual address space (nltk/numpy/scipy reserve a lot of VM)
MAX_OUTPUT_BYTES = 1 * 1024 * 1024  # 1 MB stdout limit
MAX_EXECUTOR_RESPONSE_BYTES = 2 * MAX_OUTPUT_BYTES  # result plus JSON envelope
MAX_FILE_SIZE_BYTES = (
    1 * 1024 * 1024
)  # 1 MB — allow stdout writes, but no large file creation
MAX_PROCESSES = 50  # Python/Node need internal threads

# Python modules safe to import inside the sandbox
SAFE_MODULES = [
    "json",
    "re",
    "math",
    "collections",
    "itertools",
    "functools",
    "string",
    "datetime",
    "decimal",
    "statistics",
    "copy",
    "difflib",
    "textwrap",
    "hashlib",
    "base64",
    "uuid",
    "enum",
    "dataclasses",
    "typing",
    "operator",
    "numbers",
    "os.path",  # Path manipulation only (basename, dirname, splitext, join)
    "struct",  # Binary data packing/unpacking
    "io",  # StringIO, BytesIO (in-memory streams)
    "csv",  # CSV parsing
    "html",  # HTML escaping
    "urllib.parse",  # URL parsing only
    # Data processing libraries (no network/filesystem/process risk)
    "PIL",
    "PIL.Image",
    "PIL.ImageStat",  # Image processing
    "numpy",  # Numerical computing
    "pandas",  # Data analysis
    # NLP / similarity libraries (used by system code evals)
    "Levenshtein",  # Edit distance
    "nltk",
    "nltk.translate",
    "nltk.translate.bleu_score",  # BLEU score
    "rouge_score",  # ROUGE score
    "scipy",
    "scipy.spatial",
    "scipy.spatial.distance",  # Cosine/euclidean distance
    "sklearn",
    "sklearn.metrics",  # ML metrics
    "jinja2",  # Template rendering
]


# os module with dangerous functions removed
def _build_safe_os_module():
    """Create a restricted os module — only safe path/string functions."""
    import os as _real_os
    import types

    safe_os = types.ModuleType("os")
    # Only expose safe attributes
    SAFE_OS_ATTRS = [
        "sep",
        "linesep",
        "devnull",
        "curdir",
        "pardir",
        "extsep",
        "altsep",
    ]
    for attr in SAFE_OS_ATTRS:
        if hasattr(_real_os, attr):
            setattr(safe_os, attr, getattr(_real_os, attr))
    # Expose os.path (read-only path manipulation)
    safe_os.path = _real_os.path
    return safe_os


_SAFE_OS = _build_safe_os_module()

# Explicit allowlists for read-only numpy/pandas module proxies inside the
# local RestrictedPython sandbox. Only pure in-memory numerical and tabular
# operations are exposed; submodules that re-export os/subprocess/ctypes
# (e.g. numpy.f2py, numpy.ctypeslib, pandas.compat) and file/network/eval
# helpers are omitted.
_NUMPY_LINALG_ALLOWED_ATTRS = (
    "LinAlgError",
    "cholesky",
    "cond",
    "cross",
    "det",
    "diagonal",
    "eig",
    "eigh",
    "eigvals",
    "eigvalsh",
    "inv",
    "lstsq",
    "matmul",
    "matrix_norm",
    "matrix_power",
    "matrix_rank",
    "matrix_transpose",
    "multi_dot",
    "norm",
    "outer",
    "pinv",
    "qr",
    "slogdet",
    "solve",
    "svd",
    "svdvals",
    "tensordot",
    "tensorinv",
    "tensorsolve",
    "trace",
    "vecdot",
    "vector_norm",
)

_NUMPY_FFT_ALLOWED_ATTRS = (
    "fft",
    "fft2",
    "fftfreq",
    "fftn",
    "fftshift",
    "hfft",
    "ifft",
    "ifft2",
    "ifftn",
    "ifftshift",
    "ihfft",
    "irfft",
    "irfft2",
    "irfftn",
    "rfft",
    "rfft2",
    "rfftfreq",
    "rfftn",
)

_NUMPY_RANDOM_ALLOWED_ATTRS = (
    "beta",
    "binomial",
    "choice",
    "default_rng",
    "exponential",
    "gamma",
    "normal",
    "permutation",
    "poisson",
    "rand",
    "randint",
    "randn",
    "random",
    "seed",
    "shuffle",
    "uniform",
)

_NUMPY_ALLOWED_ATTRS = (
    "False_",
    "NAN",
    "NINF",
    "PINF",
    "True_",
    "abs",
    "absolute",
    "add",
    "all",
    "allclose",
    "amax",
    "amin",
    "angle",
    "any",
    "append",
    "arange",
    "arccos",
    "arccosh",
    "arcsin",
    "arcsinh",
    "arctan",
    "arctan2",
    "arctanh",
    "argmax",
    "argmin",
    "argpartition",
    "argsort",
    "argwhere",
    "around",
    "array",
    "array_equal",
    "array_equiv",
    "array_split",
    "asanyarray",
    "asarray",
    "ascontiguousarray",
    "atleast_1d",
    "atleast_2d",
    "atleast_3d",
    "average",
    "bincount",
    "bitwise_and",
    "bitwise_not",
    "bitwise_or",
    "bitwise_xor",
    "block",
    "bool_",
    "broadcast_arrays",
    "broadcast_to",
    "bytes_",
    "can_cast",
    "cbrt",
    "ceil",
    "choose",
    "clip",
    "column_stack",
    "complex128",
    "complex64",
    "complexfloating",
    "compress",
    "concatenate",
    "conj",
    "conjugate",
    "convolve",
    "copysign",
    "copy",
    "corrcoef",
    "correlate",
    "cos",
    "cosh",
    "cov",
    "cross",
    "cumprod",
    "cumsum",
    "datetime64",
    "deg2rad",
    "degrees",
    "delete",
    "diag",
    "diag_indices",
    "diagflat",
    "diagonal",
    "diff",
    "digitize",
    "divide",
    "divmod",
    "dot",
    "dsplit",
    "dstack",
    "dtype",
    "e",
    "ediff1d",
    "einsum",
    "empty",
    "empty_like",
    "equal",
    "euler_gamma",
    "exp",
    "exp2",
    "expand_dims",
    "expm1",
    "extract",
    "eye",
    "fabs",
    "finfo",
    "fix",
    "flatnonzero",
    "flip",
    "fliplr",
    "flipud",
    "float16",
    "float32",
    "float64",
    "float_power",
    "floating",
    "floor",
    "floor_divide",
    "fmax",
    "fmin",
    "fmod",
    "frombuffer",
    "fromiter",
    "fromstring",
    "full",
    "full_like",
    "gcd",
    "generic",
    "geomspace",
    "gradient",
    "greater",
    "greater_equal",
    "heaviside",
    "histogram",
    "histogram2d",
    "histogramdd",
    "hsplit",
    "hstack",
    "hypot",
    "i0",
    "identity",
    "iinfo",
    "imag",
    "in1d",
    "indices",
    "inexact",
    "inf",
    "inner",
    "insert",
    "int16",
    "int32",
    "int64",
    "int8",
    "intc",
    "integer",
    "interp",
    "intersect1d",
    "intp",
    "invert",
    "isclose",
    "iscomplex",
    "iscomplexobj",
    "isfinite",
    "isin",
    "isinf",
    "isnan",
    "isneginf",
    "isposinf",
    "isreal",
    "isrealobj",
    "isscalar",
    "kron",
    "lcm",
    "left_shift",
    "less",
    "less_equal",
    "lexsort",
    "linspace",
    "log",
    "log10",
    "log1p",
    "log2",
    "logaddexp",
    "logaddexp2",
    "logical_and",
    "logical_not",
    "logical_or",
    "logical_xor",
    "logspace",
    "matmul",
    "max",
    "maximum",
    "mean",
    "median",
    "meshgrid",
    "min",
    "minimum",
    "mod",
    "moveaxis",
    "multiply",
    "nan",
    "nan_to_num",
    "nanargmax",
    "nanargmin",
    "nancumprod",
    "nancumsum",
    "nanmax",
    "nanmean",
    "nanmedian",
    "nanmin",
    "nanpercentile",
    "nanprod",
    "nanquantile",
    "nanstd",
    "nansum",
    "nanvar",
    "ndarray",
    "ndim",
    "negative",
    "newaxis",
    "nonzero",
    "not_equal",
    "number",
    "ones",
    "ones_like",
    "outer",
    "pad",
    "partition",
    "percentile",
    "pi",
    "polyfit",
    "polyval",
    "positive",
    "power",
    "prod",
    "ptp",
    "put",
    "put_along_axis",
    "quantile",
    "rad2deg",
    "radians",
    "ravel",
    "ravel_multi_index",
    "real",
    "reciprocal",
    "remainder",
    "repeat",
    "reshape",
    "resize",
    "result_type",
    "right_shift",
    "rint",
    "roll",
    "rollaxis",
    "roots",
    "rot90",
    "round",
    "row_stack",
    "searchsorted",
    "select",
    "setdiff1d",
    "setxor1d",
    "shape",
    "sign",
    "signbit",
    "signedinteger",
    "sin",
    "sinc",
    "sinh",
    "size",
    "sort",
    "split",
    "sqrt",
    "square",
    "squeeze",
    "stack",
    "std",
    "str_",
    "subtract",
    "sum",
    "swapaxes",
    "take",
    "take_along_axis",
    "tan",
    "tanh",
    "tensordot",
    "tile",
    "timedelta64",
    "trace",
    "transpose",
    "trapezoid",
    "trapz",
    "tri",
    "tril",
    "tril_indices",
    "trim_zeros",
    "triu",
    "triu_indices",
    "true_divide",
    "trunc",
    "uint16",
    "uint32",
    "uint64",
    "uint8",
    "uintc",
    "uintp",
    "union1d",
    "unique",
    "unravel_index",
    "unsignedinteger",
    "unwrap",
    "vander",
    "var",
    "vdot",
    "vsplit",
    "vstack",
    "where",
    "zeros",
    "zeros_like",
)

_PANDAS_ALLOWED_ATTRS = (
    "BooleanDtype",
    "Categorical",
    "CategoricalDtype",
    "CategoricalIndex",
    "DataFrame",
    "DateOffset",
    "DatetimeIndex",
    "Float64Dtype",
    "Grouper",
    "Index",
    "Int64Dtype",
    "Interval",
    "IntervalIndex",
    "MultiIndex",
    "NA",
    "NaT",
    "NamedAgg",
    "Period",
    "PeriodIndex",
    "RangeIndex",
    "Series",
    "StringDtype",
    "Timedelta",
    "TimedeltaIndex",
    "Timestamp",
    "array",
    "bdate_range",
    "concat",
    "crosstab",
    "cut",
    "date_range",
    "factorize",
    "from_dummies",
    "get_dummies",
    "infer_freq",
    "interval_range",
    "isna",
    "isnull",
    "json_normalize",
    "melt",
    "merge",
    "merge_asof",
    "merge_ordered",
    "notna",
    "notnull",
    "period_range",
    "pivot",
    "pivot_table",
    "qcut",
    "timedelta_range",
    "to_datetime",
    "to_numeric",
    "to_timedelta",
    "unique",
    "value_counts",
    "wide_to_long",
)

_BLOCKED_NUMPY_OBJECT_ATTRS = (
    "bit_generator",
    "cffi",
    "ctypes",
    "dump",
    "dumps",
    "tofile",
)

_BLOCKED_PANDAS_OBJECT_ATTRS = (
    "boxplot",
    "eval",
    "hist",
    "plot",
    "query",
    "style",
    "to_clipboard",
    "to_csv",
    "to_excel",
    "to_feather",
    "to_gbq",
    "to_hdf",
    "to_html",
    "to_json",
    "to_latex",
    "to_markdown",
    "to_orc",
    "to_parquet",
    "to_pickle",
    "to_sql",
    "to_stata",
    "to_string",
    "to_xml",
)

_BLOCKED_FRAME_ATTRS = (
    "ag_code",
    "ag_frame",
    "cr_code",
    "cr_frame",
    "f_back",
    "f_builtins",
    "f_code",
    "f_globals",
    "f_locals",
    "gi_code",
    "gi_frame",
    "tb_frame",
)

# JS modules blocked (everything dangerous)
JS_BLOCKED_MODULES = [
    "fs",
    "child_process",
    "net",
    "http",
    "https",
    "dgram",
    "tls",
    "cluster",
    "worker_threads",
    "os",
    "path",
    "vm",
    "v8",
    "stream",
    "dns",
    "readline",
    "repl",
    "inspector",
    "perf_hooks",
    "async_hooks",
    "crypto",
    "zlib",
    "url",
    "querystring",
    "module",
    "fs/promises",
    "timers",
    "diagnostics_channel",
    "trace_events",
    "wasi",
    "node:fs",
    "node:child_process",
    "node:net",
    "node:http",
    "node:os",
    "node:path",
    "node:vm",
    "node:crypto",
]


# ---------------------------------------------------------------------------
# Python sandbox wrapper script
# ---------------------------------------------------------------------------
def _build_python_sandbox_script(user_code: str, input_data: dict) -> str:
    """Build a self-contained Python script that runs user code in RestrictedPython."""
    safe_modules_json = json.dumps(SAFE_MODULES)
    input_json = json.dumps(input_data, default=str)
    proxy_config_json = json.dumps(
        {
            "numpy": list(_NUMPY_ALLOWED_ATTRS),
            "numpy_linalg": list(_NUMPY_LINALG_ALLOWED_ATTRS),
            "numpy_fft": list(_NUMPY_FFT_ALLOWED_ATTRS),
            "numpy_random": list(_NUMPY_RANDOM_ALLOWED_ATTRS),
            "pandas": list(_PANDAS_ALLOWED_ATTRS),
            "blocked_numpy_obj": list(_BLOCKED_NUMPY_OBJECT_ATTRS),
            "blocked_pandas_obj": list(_BLOCKED_PANDAS_OBJECT_ATTRS),
            "blocked_frame": list(_BLOCKED_FRAME_ATTRS),
        }
    )

    return textwrap.dedent(f"""\
import json
import sys
import inspect
import collections
import copy
import datetime
import decimal
import difflib
import functools
import itertools
import math
import re
import statistics
import string
import textwrap
import hashlib
import base64
import struct
import io
import csv
import html
import os
import os.path
import urllib.parse
import types

# Build a safe os module — only path functions and constants, no system/exec/fork/env
_safe_os = types.ModuleType("os")
for _attr in ["sep", "linesep", "devnull", "curdir", "pardir", "extsep", "altsep"]:
    if hasattr(os, _attr):
        setattr(_safe_os, _attr, getattr(os, _attr))
_safe_os.path = os.path

def main():
    try:
        from RestrictedPython import compile_restricted_exec
        from RestrictedPython.Eval import (
            default_guarded_getattr,
            default_guarded_getitem,
            default_guarded_getiter,
        )
        from RestrictedPython.Guards import guarded_unpack_sequence
    except ImportError:
        print(json.dumps({{"status": "error", "data": "RestrictedPython not installed"}}))
        return

    SAFE_MODULES = {safe_modules_json}
    _PROXY_CFG = json.loads({repr(proxy_config_json)})
    _PROXIED_ROOTS = frozenset({{"numpy", "pandas"}})
    _BLOCKED_NUMPY_OBJ = frozenset(_PROXY_CFG["blocked_numpy_obj"])
    _BLOCKED_PANDAS_OBJ = frozenset(_PROXY_CFG["blocked_pandas_obj"])
    _BLOCKED_FRAME = frozenset(_PROXY_CFG["blocked_frame"])
    _PANDAS_DISPATCH = frozenset({{
        "agg", "aggregate", "apply", "applymap", "transform",
    }})
    # Method names a string func must not name: they re-dispatch to another
    # method with caller-supplied arguments.
    _PANDAS_STRING_DISPATCH = _PANDAS_DISPATCH | frozenset({{"map", "pipe"}})

    class _SafeModuleProxy:
        __slots__ = ("_name", "_attrs")

        def __init__(self, mod_name, attrs):
            object.__setattr__(self, "_name", mod_name)
            object.__setattr__(self, "_attrs", types.MappingProxyType(dict(attrs)))

        def __getattr__(self, attr):
            attrs = object.__getattribute__(self, "_attrs")
            if attr in attrs:
                return attrs[attr]
            mod_name = object.__getattribute__(self, "_name")
            raise AttributeError(
                f"Attribute '{{attr}}' is not allowed on sandboxed module '{{mod_name}}'"
            )

        def __setattr__(self, attr, value):
            raise AttributeError("Sandboxed module proxies are read-only")

        def __delattr__(self, attr):
            raise AttributeError("Sandboxed module proxies are read-only")

        def __dir__(self):
            return sorted(object.__getattribute__(self, "_attrs"))

        def __repr__(self):
            mod_name = object.__getattribute__(self, "_name")
            return f"<sandboxed module '{{mod_name}}'>"

    def _build_proxy(mod_name, real_mod, allowed_attrs, extra=None):
        attrs = {{}}
        for attr in allowed_attrs:
            if hasattr(real_mod, attr):
                val = getattr(real_mod, attr)
                if not isinstance(val, types.ModuleType):
                    attrs[attr] = val
        if extra:
            attrs.update(extra)
        return _SafeModuleProxy(mod_name, attrs)

    SAFE_MODULE_MAP = {{}}
    _PROXIED_MODULES = {{}}
    _ALLOWED_RETURNED_MODULES = {{_safe_os, os.path}}
    for name in SAFE_MODULES:
        top = name.split(".")[0]
        if top in _PROXIED_ROOTS or top == "os":
            continue
        try:
            top_mod = __import__(name)
            SAFE_MODULE_MAP[name] = top_mod
            _ALLOWED_RETURNED_MODULES.add(top_mod)
            parts = name.split(".")
            for idx in range(1, len(parts) + 1):
                sub = sys.modules.get(".".join(parts[:idx]))
                if isinstance(sub, types.ModuleType):
                    _ALLOWED_RETURNED_MODULES.add(sub)
        except ImportError:
            pass

    if "numpy" in SAFE_MODULES:
        try:
            import numpy as _real_numpy

            _np_extra = {{}}
            for _sub_name, _cfg_key in (
                ("linalg", "numpy_linalg"),
                ("fft", "numpy_fft"),
                ("random", "numpy_random"),
            ):
                _real_sub = getattr(_real_numpy, _sub_name, None)
                if _real_sub is not None:
                    _sub_proxy = _build_proxy(
                        f"numpy.{{_sub_name}}", _real_sub, _PROXY_CFG[_cfg_key]
                    )
                    _np_extra[_sub_name] = _sub_proxy
                    _PROXIED_MODULES[f"numpy.{{_sub_name}}"] = _sub_proxy
            _safe_numpy = _build_proxy(
                "numpy", _real_numpy, _PROXY_CFG["numpy"], extra=_np_extra
            )
            SAFE_MODULE_MAP["numpy"] = _safe_numpy
            _PROXIED_MODULES["numpy"] = _safe_numpy
        except ImportError:
            pass

    if "pandas" in SAFE_MODULES:
        try:
            import pandas as _real_pandas

            _safe_pandas = _build_proxy(
                "pandas", _real_pandas, _PROXY_CFG["pandas"]
            )
            SAFE_MODULE_MAP["pandas"] = _safe_pandas
            _PROXIED_MODULES["pandas"] = _safe_pandas
        except ImportError:
            pass

    # Replace os with safe version (no system/exec/fork/environ)
    SAFE_MODULE_MAP["os"] = _safe_os
    SAFE_MODULE_MAP["os.path"] = os.path
    _ALLOWED_RETURNED_MODULES.discard(os)
    _ALLOWED_RETURNED_MODULES.discard(sys)

    def _check_pandas_func_arg(arg, depth=0):
        if depth > 4:
            return
        if isinstance(arg, str):
            if (
                arg.startswith("_")
                or arg in _BLOCKED_PANDAS_OBJ
                or arg in _PANDAS_STRING_DISPATCH
            ):
                raise AttributeError(
                    f"Access to '{{arg}}' is not allowed on pandas objects"
                )
        elif isinstance(arg, (list, tuple, set)):
            for item in arg:
                _check_pandas_func_arg(item, depth + 1)
        elif isinstance(arg, dict):
            for item in arg.values():
                _check_pandas_func_arg(item, depth + 1)
        else:
            aggfunc = getattr(arg, "aggfunc", None)
            if aggfunc is not None:
                _check_pandas_func_arg(aggfunc, depth + 1)

    def _wrap_pandas_dispatch(fn, is_unbound=False):
        def _guarded(*args, **kwargs):
            # A string func can name another dispatch method whose own
            # arguments are forwarded positionally or by keyword, e.g.
            # df.agg("apply", 0, "to_csv", path_or_buf=...). Check every
            # argument and keyword value, not just the func slot.
            first_idx = 1 if is_unbound else 0
            for arg in args[first_idx:]:
                _check_pandas_func_arg(arg)
            for value in kwargs.values():
                _check_pandas_func_arg(value)
            return fn(*args, **kwargs)
        return _guarded

    def safe_getattr(obj, name):
        if name in _BLOCKED_FRAME:
            raise AttributeError(f"Access to '{{name}}' is not allowed")
        if isinstance(obj, _SafeModuleProxy):
            if name.startswith("_"):
                raise AttributeError(f"Access to '{{name}}' is not allowed")
            return getattr(obj, name)
        owner_mod = (
            obj.__module__
            if isinstance(obj, type)
            else getattr(type(obj), "__module__", "")
        )
        root = owner_mod.split(".")[0] if isinstance(owner_mod, str) else ""
        if root == "numpy" and name in _BLOCKED_NUMPY_OBJ:
            raise AttributeError(
                f"Access to '{{name}}' is not allowed on numpy objects"
            )
        if root == "pandas" and name in _BLOCKED_PANDAS_OBJ:
            raise AttributeError(
                f"Access to '{{name}}' is not allowed on pandas objects"
            )
        val = default_guarded_getattr(obj, name)
        if isinstance(val, types.ModuleType) and val not in _ALLOWED_RETURNED_MODULES:
            raise AttributeError(f"Access to module '{{name}}' is not allowed")
        if root == "pandas" and name in _PANDAS_DISPATCH and callable(val):
            return _wrap_pandas_dispatch(val, isinstance(obj, type))
        return val

    def safe_import(name, globals_=None, locals_=None, fromlist=(), level=0):
        if level != 0:
            raise ImportError("Relative imports are not allowed")
        # Handle dotted imports: "os.path" → return safe os (which has .path)
        # "urllib.parse" → return urllib module
        top = name.split(".")[0]
        if top in _PROXIED_ROOTS:
            if name not in _PROXIED_MODULES:
                raise ImportError(
                    f"Import of '{{name}}' is not allowed. Allowed: {{', '.join(sorted(SAFE_MODULE_MAP.keys()))}}"
                )
            return _PROXIED_MODULES[name] if fromlist else _PROXIED_MODULES[top]
        if top in SAFE_MODULE_MAP:
            mod = SAFE_MODULE_MAP[top]
            # For "from X import Y" (fromlist), return the top module
            # Python will extract Y from it
            return mod
        if name in SAFE_MODULE_MAP:
            return SAFE_MODULE_MAP[name]
        raise ImportError(f"Import of '{{name}}' is not allowed. Allowed: {{', '.join(sorted(SAFE_MODULE_MAP.keys()))}}")

    BLOCKED_BUILTINS = frozenset({{
        "exec", "eval", "compile", "open", "__import__",
        "globals", "locals", "getattr", "setattr", "delattr",
        "breakpoint", "input", "exit", "quit", "memoryview",
        "vars", "dir", "type", "super", "classmethod", "staticmethod",
        "property", "__build_class__",
    }})

    import builtins as _builtins
    safe_builtins = {{}}
    for name in dir(_builtins):
        if name.startswith("_"):
            continue
        if name in BLOCKED_BUILTINS:
            continue
        safe_builtins[name] = getattr(_builtins, name)
    for blocked in BLOCKED_BUILTINS:
        safe_builtins.pop(blocked, None)

    class PrintCollector:
        def __init__(self):
            self._lines = []
        def __call__(self, *args, **kwargs):
            sep = kwargs.get("sep", " ")
            end = kwargs.get("end", "\\n")
            self._lines.append(sep.join(str(a) for a in args) + end)

    def print_factory():
        return PrintCollector()

    def write_guard(ob):
        if isinstance(ob, (dict, list, set)):
            return ob
        raise TypeError(f"Cannot modify object of type {{type(ob).__name__}}")

    INPLACE_OPS = {{
        "+=": lambda x, y: x + y, "-=": lambda x, y: x - y,
        "*=": lambda x, y: x * y, "/=": lambda x, y: x / y,
        "//=": lambda x, y: x // y, "%=": lambda x, y: x % y,
        "**=": lambda x, y: x ** y,
    }}
    def safe_inplace(op, x, y):
        if isinstance(op, str):
            fn = INPLACE_OPS.get(op)
            if fn: return fn(x, y)
            raise ValueError(f"Unsupported: {{op}}")
        return op(x, y)

    user_code = {repr(user_code)}
    input_data = json.loads({repr(input_json)})

    result = compile_restricted_exec(user_code)
    if result.errors:
        print(json.dumps({{"status": "error", "data": "Compilation errors: " + "; ".join(result.errors)}}))
        return

    # Add safe_import to builtins so `from X import Y` works in restricted code
    safe_builtins["__import__"] = safe_import

    restricted_globals = {{
        "__builtins__": safe_builtins,
        "__name__": "__restricted__",
        "__metaclass__": type,
        "_getattr_": safe_getattr,
        "_getitem_": default_guarded_getitem,
        "_getiter_": default_guarded_getiter,
        "_write_": write_guard,
        "_print_": print_factory,
        "_inplacevar_": safe_inplace,
        "_unpack_sequence_": guarded_unpack_sequence,
        "_iter_unpack_sequence_": guarded_unpack_sequence,
    }}

    try:
        exec(result.code, restricted_globals)
    except Exception as e:
        print(json.dumps({{"status": "error", "data": f"Execution error: {{e}}"}}))
        return

    fn = restricted_globals.get("evaluate") or restricted_globals.get("main")
    if not callable(fn):
        print(json.dumps({{"status": "error", "data": "Code must define evaluate() or main()"}}))
        return

    try:
        # Provide defaults for standard eval function args if not in input_data
        try:
            sig = inspect.signature(fn)
            params = list(sig.parameters.keys())
        except (ValueError, TypeError):
            params = []
        # Build context with row data from all kwargs (so context["row"] works)
        auto_context = {{"row": dict(input_data), "dataset_name": input_data.get("dataset_name", "")}}
        std_defaults = {{"input": None, "output": None, "expected": None, "context": auto_context}}
        call_args = {{}}
        for p in params:
            if p == "kwargs" or p.startswith("**"):
                continue
            if p in input_data:
                call_args[p] = input_data[p]
            elif p in std_defaults:
                call_args[p] = std_defaults[p]
        # Add remaining input_data as kwargs
        for k, v in input_data.items():
            if k not in call_args:
                call_args[k] = v
        output = fn(**call_args)
        # Normalize output
        if isinstance(output, dict):
            if "score" in output:
                output["result"] = output.pop("score")
            json_output = json.dumps(output, default=str)
        elif isinstance(output, bool):
            json_output = json.dumps({{"result": float(output), "reason": "Boolean result"}})
        elif isinstance(output, (int, float)):
            json_output = json.dumps({{"result": float(min(max(output, 0), 1)), "reason": "Numeric score"}})
        elif output is None:
            json_output = json.dumps({{"status": "skip", "data": None}})
        else:
            json_output = json.dumps({{"result": float(bool(output)), "reason": str(output)}})
        print(json.dumps({{"status": "success", "data": json.loads(json_output)}}))
    except Exception as e:
        print(json.dumps({{"status": "error", "data": f"Function error: {{e}}"}}))

if __name__ == "__main__":
    main()
""")


def _build_js_sandbox_single_file(user_code: str, input_data: dict) -> str:
    """Build a SINGLE JS file that runs user code inside a scope with no require/process/module.

    Strategy: The file itself has access to require/process (it's a CommonJS module).
    We use that access to read the user code, then execute it inside a Function()
    that does NOT have require/process/module in its closure scope.

    Function() constructor creates a function with ONLY global scope — no local
    closure over require/process/module. Combined with deleting these from global,
    user code cannot access them.
    """
    input_json = json.dumps(input_data, default=str)
    # Escape for embedding in a JS string literal
    escaped_code = (
        user_code.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )

    return f"""'use strict';

// ── Phase 1: Capture what we need BEFORE lockdown ──
const _write = process.stdout.write.bind(process.stdout);
const _stringify = JSON.stringify;
const _freeze = Object.freeze;
const _defineProperty = Object.defineProperty;
const _getPrototypeOf = Object.getPrototypeOf;

// ── Phase 2: Lock down Function.prototype.constructor ──
// This prevents: this.constructor.constructor("return process")()
try {{
    const FP = _getPrototypeOf(function(){{}});
    _defineProperty(FP, 'constructor', {{
        value: undefined,
        writable: false,
        configurable: false,
    }});
}} catch(e) {{}}

// ── Phase 3: Nuke ALL dangerous globals ──
delete globalThis.require;
delete globalThis.module;
delete globalThis.exports;
delete globalThis.__filename;
delete globalThis.__dirname;
delete globalThis.Buffer;
delete globalThis.global;

// Replace process with a frozen stub (no env, no exit, no binding)
const frozenProcess = _freeze(Object.create(null));
globalThis.process = frozenProcess;

// ── Phase 4: Execute user code inside a Function (no closure over require) ──
const userCodeStr = '{escaped_code}';
const inputData = {input_json};

try {{
    // Function() creates code with ONLY global scope — require is not in scope
    // since we deleted it from globalThis above
    const sandboxedFn = new Function('inputData', '__write', '__stringify',
        userCodeStr + `;
        var _result;
        if (typeof evaluate === 'function') _result = evaluate(inputData);
        else if (typeof main === 'function') _result = main(inputData);
        else {{ __write(__stringify({{status: "error", data: "Must define evaluate() or main()"}})); return; }}

        if (_result !== undefined && _result !== null) {{
            if (typeof _result === 'object' && 'score' in _result) {{
                _result.result = _result.score;
                delete _result.score;
            }}
            __write(__stringify({{status: "success", data: _result}}));
        }} else {{
            __write(__stringify({{status: "skip", data: null}}));
        }}
    `);

    sandboxedFn(inputData, _write, _stringify);
}} catch (e) {{
    _write(_stringify({{status: "error", data: "Runtime error: " + e.message}}));
}}
"""


# ---------------------------------------------------------------------------
# OS-level resource limits (applied in subprocess preexec_fn)
# ---------------------------------------------------------------------------
def _set_resource_limits():
    """Apply strict resource limits before exec. Called in forked child.

    This runs in the child process BEFORE the user code. It:
    - Caps memory, CPU, file size, processes
    - Closes all file descriptors except stdin/stdout/stderr
    - Clears all environment variables
    """
    # Imported here, not at module scope: `resource` is POSIX-only, and this
    # module is loaded at Django startup (via SETUP_ERROR_MESSAGES), so a
    # module-level import made the whole backend unimportable where it is
    # missing. Only the forked child ever needs it.
    import resource

    # Memory limit — skip on emulated architectures (Rosetta/QEMU)
    # where even RLIMIT_DATA breaks mmap. On native Linux production,
    # Docker --memory flag or cgroups handle this at container level.
    # The subprocess timeout (30s) + RestrictedPython provide the safety net.

    # CPU time limit (seconds)
    try:
        resource.setrlimit(
            resource.RLIMIT_CPU, (DEFAULT_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS + 5)
        )
    except (ValueError, resource.error):
        pass

    # No file creation/writes
    try:
        resource.setrlimit(
            resource.RLIMIT_FSIZE, (MAX_FILE_SIZE_BYTES, MAX_FILE_SIZE_BYTES)
        )
    except (ValueError, resource.error):
        pass

    # No forking
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (MAX_PROCESSES, MAX_PROCESSES))
    except (ValueError, resource.error):
        pass

    # No core dumps
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, resource.error):
        pass

    # Close all file descriptors beyond stdin/stdout/stderr
    # This prevents reading any open files from the parent process
    try:
        max_fd = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        for fd in range(3, min(max_fd, 1024)):
            try:
                os.close(fd)
            except OSError:
                pass
    except Exception:
        pass

    # Clear ALL environment variables — no secrets leak
    os.environ.clear()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def _executor_unreachable(reason: object) -> bool:
    """Whether a URLError reason means the request never reached the executor."""
    if isinstance(reason, socket.gaierror):
        return True
    return isinstance(reason, OSError) and reason.errno in _UNREACHABLE_ERRNOS


_EXECUTOR_TIMEOUT_REASON = "timed out"
# What the executor call returns when it does not answer in time, so callers
# can tell a retryable timeout from an eval that failed.
EXECUTOR_TIMEOUT_MESSAGE = f"Code executor error: {_EXECUTOR_TIMEOUT_REASON}"


def _executor_error(language: str, message: str, error: str) -> dict:
    logger.warning("code_executor_service_error", language=language, error=error)
    return {"status": "error", "data": f"Code executor error: {message}"}


def _executor_token() -> str:
    return (os.environ.get(CODE_EXECUTOR_TOKEN_ENV) or "").strip()


def _executor_refusal(error: urllib.error.HTTPError) -> str | None:
    """The executor's own error code for a refused call, if it sent one."""
    try:
        body = json.loads(error.read(4096).decode("utf-8"))
    except Exception:  # noqa: BLE001 - unreadable/malformed error body falls back to generic status refusal
        return None
    return body.get("error") if isinstance(body, dict) else None


def _token_refusal(language: str, error: urllib.error.HTTPError) -> dict | None:
    """A setup error for an executor that refused the call over its token."""
    if error.code == 401:
        message = EXECUTOR_TOKEN_INVALID_MESSAGE
    elif (
        error.code == 503 and _executor_refusal(error) == "executor_token_unconfigured"
    ):
        message = EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE
    else:
        return None
    logger.warning(
        "code_executor_token_refused",
        language=language,
        status=error.code,
        token_sent=bool(_executor_token()),
    )
    return {"status": "error", "data": message, "setup_error": True}


def _call_executor_service(
    code: str,
    input_data: dict,
    language: str,
    timeout: int,
    *,
    response_timeout: float | None = None,
    request_options: dict | None = None,
) -> dict | None:
    """Call the nsjail code-executor service via HTTP.

    Returns None only when the executor cannot be reached (DNS failure,
    connection refused, no route) or none is configured (empty
    CODE_EXECUTOR_URL). Any answer from it, including an HTTP error, a timeout
    or an unusable body, is returned as a result.

    ``timeout`` is the run's own limit, which the executor enforces. The wait
    for its answer is that plus 10 s, unless ``response_timeout`` sets it
    (the setup screen's test evaluation, which must answer quickly).

    ``request_options`` adds request-level fields the executor understands
    (``network``, ``require_sandbox``, ``max_output_bytes``, ``memory_mb``).
    They never replace the four fields above.
    """
    if not CODE_EXECUTOR_URL.strip():
        # Not deployed (the Helm chart with codeExecutor.enabled=false): the
        # same as an executor that cannot be reached.
        logger.warning(
            "code_executor_service_unavailable",
            language=language,
            error="CODE_EXECUTOR_URL is empty",
        )
        return None
    try:
        # default=str so non-JSON-native types coming through trace/span column
        # mapping (Decimal from clickhouse-driver, datetime, UUID) serialize
        # cleanly. The eval body still gets a string for those keys, which
        # matches what `str(kwargs.get(...))` already expects in every system eval.
        payload = json.dumps(
            {
                **(request_options or {}),
                "code": code,
                "input_data": input_data,
                "language": language,
                "timeout": timeout,
            },
            default=str,
        ).encode("utf-8")

        headers = {"Content-Type": "application/json"}
        token = _executor_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"{CODE_EXECUTOR_URL}/execute",
            data=payload,
            headers=headers,
            method="POST",
        )
        wait = timeout + 10 if response_timeout is None else response_timeout
        with urllib.request.urlopen(req, timeout=wait) as resp:
            body = resp.read(MAX_EXECUTOR_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        refused = _token_refusal(language, e)
        if refused is not None:
            return refused
        return _executor_error(language, f"HTTP {e.code}", str(e))
    except urllib.error.URLError as e:
        if _executor_unreachable(e.reason):
            logger.warning(
                "code_executor_service_unavailable",
                language=language,
                error=str(e.reason),
            )
            return None
        if isinstance(e.reason, TimeoutError):
            return _executor_error(language, _EXECUTOR_TIMEOUT_REASON, str(e.reason))
        return _executor_error(language, "request failed", str(e.reason))
    except TimeoutError as e:
        return _executor_error(language, _EXECUTOR_TIMEOUT_REASON, str(e))
    except Exception as e:
        return _executor_error(language, "request failed", str(e))

    if len(body) > MAX_EXECUTOR_RESPONSE_BYTES:
        return _executor_error(language, "response too large", f"{len(body)} bytes")
    try:
        result = json.loads(body.decode("utf-8"))
    except ValueError as e:
        return _executor_error(language, "invalid response", str(e))
    if not isinstance(result, dict) or "status" not in result:
        return _executor_error(language, "invalid response", "no status in response")

    logger.info(
        "code_executor_service_used", language=language, status=result.get("status")
    )
    # What the sandbox refused is typed here, by this client, from the error
    # the executor relayed; the answer's own key is never kept.
    return _typed_policy_refusal(result)


def _local_fallback_allowed(language: str) -> bool:
    """A setting cannot attest to a separately provisioned kernel boundary.

    The worker has no verified executor egress policy. Never run eval code
    here, even for self-hosted installs with CODE_EXECUTOR_LOCAL_FALLBACK set.
    The dedicated executor owns both nsjail and guarded subprocess modes.
    """
    logger.warning(
        "code_executor_local_fallback_refused",
        language=language,
        error_code="EGRESS_POLICY_UNAVAILABLE",
    )
    return False


def execute_sandboxed_python(
    code: str,
    input_data: dict,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    *,
    response_timeout: float | None = None,
) -> dict:
    """
    Execute Python code in a production-grade sandbox.

    Runs on the nsjail code-executor service (Tier 1: full namespace isolation).
    Uses the RestrictedPython subprocess sandbox (Tier 2) only when the executor
    is unreachable and the local fallback is enabled. ``response_timeout``
    bounds the wait for the executor's answer (see _call_executor_service).
    """
    result = _call_executor_service(
        code, input_data, "python", timeout, response_timeout=response_timeout
    )
    if result is not None:
        return result
    if not _local_fallback_allowed("python"):
        return {
            "status": "error",
            "data": EXECUTOR_UNAVAILABLE_MESSAGE,
            "setup_error": True,
            "error_code": "EGRESS_POLICY_UNAVAILABLE",
        }
    script = _build_python_sandbox_script(code, input_data)

    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, prefix="sandbox_"
    ) as f:
        f.write(script)
        script_path = f.name

    try:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                script_path,
            ],  # -I: isolated mode (no user site, no PYTHONPATH)
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=_set_resource_limits,
            # Numeric libraries may otherwise start one thread per host CPU and
            # exhaust the sandbox's RLIMIT_NPROC before user code can execute.
            env={
                "PYTHONDONTWRITEBYTECODE": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
            },
            cwd="/tmp",
        )

        stdout = result.stdout.strip()
        if not stdout:
            stderr = result.stderr.strip()[:500]
            if result.returncode == -signal.SIGKILL:
                return {
                    "status": "error",
                    "data": "Process killed — likely exceeded memory limit (128MB)",
                }
            if result.returncode == -signal.SIGXCPU:
                return {
                    "status": "error",
                    "data": f"CPU time limit exceeded ({timeout}s)",
                }
            return {
                "status": "error",
                "data": f"No output from sandbox. Exit code: {result.returncode}. Stderr: {stderr}",
            }

        # Limit output size
        if len(stdout) > MAX_OUTPUT_BYTES:
            return {
                "status": "error",
                "data": f"Output too large ({len(stdout)} bytes, max {MAX_OUTPUT_BYTES})",
            }

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {
                "status": "error",
                "data": f"Invalid JSON from sandbox: {stdout[:200]}",
            }

    except subprocess.TimeoutExpired:
        return {"status": "error", "data": f"Execution timed out ({timeout}s)"}
    except Exception as e:
        logger.error("sandbox_execution_failed", error=str(e))
        return {"status": "error", "data": f"Sandbox error: {e}"}
    finally:
        try:
            os.remove(script_path)
        except OSError:
            pass


def execute_sandboxed_javascript(
    code: str, input_data: dict, timeout: int = DEFAULT_TIMEOUT_SECONDS
) -> dict:
    """
    Execute JavaScript code in a sandboxed subprocess.

    Runs on the nsjail code-executor service (Tier 1). Uses the local
    Function() sandbox (Tier 2) only when the executor is unreachable and the
    local fallback is enabled.
    """
    result = _call_executor_service(code, input_data, "javascript", timeout)
    if result is not None:
        return result
    if not _local_fallback_allowed("javascript"):
        return {
            "status": "error",
            "data": EXECUTOR_UNAVAILABLE_MESSAGE,
            "setup_error": True,
            "error_code": "EGRESS_POLICY_UNAVAILABLE",
        }

    # Fallback: local sandbox
    """
    """
    # Check if Node.js is available
    node_path = None
    for candidate in ["/usr/local/bin/node", "/usr/bin/node"]:
        if os.path.isfile(candidate):
            node_path = candidate
            break

    if not node_path:
        return {"status": "error", "data": LOCAL_NO_NODE_MESSAGE, "setup_error": True}

    script = _build_js_sandbox_single_file(code, input_data)

    script_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".js", delete=False, prefix="sandbox_"
        ) as f:
            f.write(script)
            script_path = f.name

        cmd = [
            node_path,
            "--no-warnings",
            "--max-old-space-size=64",
            "--stack-size=1024",
            script_path,
        ]

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"PATH": os.path.dirname(node_path)},  # Minimal env — no secrets
            cwd="/tmp",
        )

        stdout = result.stdout.strip()
        if not stdout:
            stderr = result.stderr.strip()[:500]
            return {
                "status": "error",
                "data": f"No output. Exit code: {result.returncode}. Stderr: {stderr}",
            }

        if len(stdout) > MAX_OUTPUT_BYTES:
            return {
                "status": "error",
                "data": f"Output too large ({len(stdout)} bytes)",
            }

        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"status": "error", "data": f"Invalid JSON: {stdout[:200]}"}

    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "data": f"JavaScript execution timed out ({timeout}s)",
        }
    except Exception as e:
        logger.error("js_sandbox_failed", error=str(e))
        return {"status": "error", "data": f"JavaScript sandbox error: {e}"}
    finally:
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass
