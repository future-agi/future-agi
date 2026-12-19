"""
Fail-closed client for the dedicated `code-executor` service.

Python and JavaScript evaluation code is sent over HTTP (with bearer auth
`CODE_EXECUTOR_API_TOKEN`) to `CODE_EXECUTOR_URL`, where each run executes in its
own non-privileged nsjail jail. When `code-executor` is unreachable, refuses
authentication, or cannot start a jail, execution fails closed with an explicit
setup error and never falls back to running untrusted code inside backend or
worker processes.
"""

import errno
import functools
import http.client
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
from typing import Any

import structlog

from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

# Code executor service URL (nsjail-based sandbox container)
CODE_EXECUTOR_URL = os.environ.get("CODE_EXECUTOR_URL", "http://code-executor:8060")
# The executor runs nothing without this bearer token (code-executor/server.py).
CODE_EXECUTOR_TOKEN_ENV = "CODE_EXECUTOR_API_TOKEN"
CODE_EXECUTOR_API_TOKEN_ENV = CODE_EXECUTOR_TOKEN_ENV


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
# The executor refused the call: 401 executor_token_invalid, or 503
# executor_token_unconfigured (code-executor/server.py).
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

# Shared constants expected by code_sandbox_cause.py
EXECUTOR_TOKEN_UNSET_CODE = "API_TOKEN_UNSET"
EXECUTOR_TOKEN_UNSET_MESSAGE = EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE
EXECUTOR_TOKEN_REFUSED = EXECUTOR_TOKEN_INVALID_MESSAGE
EXECUTOR_TOKEN_SHORT_MESSAGE = (
    "This app's CODE_EXECUTOR_API_TOKEN is under 32 characters, so code evals are "
    "not sent to the code executor. Set the code-executor service's token, at least "
    "32 characters, on every backend service. See INSTALLATION.md, Code evals and "
    "the sandbox."
)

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
        EXECUTOR_TOKEN_SHORT_MESSAGE,
    }
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT_SECONDS = 30
MAX_MEMORY_BYTES = (
    1024 * 1024 * 1024
)  # 1 GB virtual address space (nltk/numpy/scipy reserve a lot of VM)
MAX_OUTPUT_BYTES = 1 * 1024 * 1024  # 1 MB stdout limit
MAX_STATUS_BYTES = 1024
MAX_EXECUTOR_RESPONSE_BYTES = 2 * MAX_OUTPUT_BYTES  # result plus JSON envelope

# Supervisor-owned fault category contract (mirrored in code-executor/server.py).
FAULT_CATEGORY_HEADER = "X-Code-Executor-Fault-Category"
FAULT_LANGUAGE_HEADER = "X-Code-Executor-Language"
FAULT_CATEGORY_NONE = "none"
FAULT_CATEGORY_SCRIPT = "script"
FAULT_CATEGORY_WRAPPER = "wrapper"
FAULT_CATEGORY_TRANSPORT = "transport"
FAULT_CATEGORY_TIMEOUT = "timeout"
FAULT_CATEGORY_RESOURCE = "resource"
FAULT_CATEGORY_MALFORMED = "malformed"
FAULT_CATEGORY_SETUP = "setup"

VALID_FAULT_CATEGORIES = frozenset(
    {
        FAULT_CATEGORY_NONE,
        FAULT_CATEGORY_SCRIPT,
        FAULT_CATEGORY_WRAPPER,
        FAULT_CATEGORY_TRANSPORT,
        FAULT_CATEGORY_TIMEOUT,
        FAULT_CATEGORY_RESOURCE,
        FAULT_CATEGORY_MALFORMED,
        FAULT_CATEGORY_SETUP,
    }
)

_VALID_CHILD_OUTCOMES = frozenset(
    {"success", "skip", "script_error", "wrapper_error", "resource_error"}
)

CODE_PROVENANCE_USER = "user"
CODE_PROVENANCE_SYSTEM = "system"
CODE_PROVENANCE_UNKNOWN = "unknown"


class SandboxResponse(dict):
    """Dict-compatible sandbox response carrying supervisor-owned fault metadata
    as attributes so equality with plain dicts is preserved and child stdout
    JSON keys can never supply ``fault_category``."""

    fault_category: str | None
    actual_language: str | None

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        fault_category: str | None = None,
        actual_language: str | None = None,
    ) -> None:
        super().__init__(payload)
        self.fault_category = fault_category
        self.actual_language = actual_language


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

_EXTRA_MODULE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)*$")

_DENIED_EXTRA_MODULE_ROOTS = frozenset(
    {
        # Process / OS
        "os",
        "posix",
        "nt",
        "sys",
        "subprocess",
        "shutil",
        "signal",
        "pty",
        "fcntl",
        "resource",
        "ctypes",
        "multiprocessing",
        "threading",
        "concurrent",
        # Import machinery & introspection
        "importlib",
        "zipimport",
        "pdb",
        "faulthandler",
        "builtins",
        "inspect",
        "pkgutil",
        "runpy",
        "code",
        "codeop",
        "compileall",
        "ast",
        "dis",
        "gc",
        "sysconfig",
        # Serialization
        "pickle",
        "cPickle",
        "marshal",
        "shelve",
        "dill",
        "cloudpickle",
        # Filesystem
        "pathlib",
        "glob",
        "tempfile",
        "io",
        "fileinput",
        "linecache",
        "mmap",
        # Networking
        "socket",
        "socketserver",
        "select",
        "ssl",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "telnetlib",
        "xmlrpc",
        "asyncio",
        # Cloud / database clients
        "boto3",
        "botocore",
        "google",
        "azure",
        "psycopg2",
        "psycopg",
        "pymysql",
        "sqlite3",
        "pymongo",
        "redis",
        "sqlalchemy",
        "celery",
        # Packaging tools
        "pip",
        "setuptools",
        "pkg_resources",
        "distutils",
        "ensurepip",
        "venv",
        # Django & app packages
        "django",
        "futureagi",
        "agentic_eval",
        "eval_engine",
    }
)


def parse_extra_safe_modules(raw: str | None) -> tuple[str, ...]:
    """Parse and validate ``CODE_EVAL_EXTRA_MODULES`` for the code-executor sandbox."""
    if not raw or not raw.strip():
        return ()

    if is_cloud_env():
        raise ValueError(
            "CODE_EVAL_EXTRA_MODULES is only supported in self-hosted deployments."
        )

    modules: list[str] = []
    for token in raw.split(","):
        name = token.strip()
        if not name:
            continue
        if not _EXTRA_MODULE_NAME_RE.match(name):
            raise ValueError(
                f"Invalid module name in CODE_EVAL_EXTRA_MODULES: {name!r}"
            )
        root = name.split(".", 1)[0]
        if root in _DENIED_EXTRA_MODULE_ROOTS:
            raise ValueError(
                f"Module {name!r} is on the CODE_EVAL_EXTRA_MODULES deny-list."
            )
        if name not in modules:
            modules.append(name)

    if modules:
        logger.warning("code_eval_extra_modules_enabled", modules=modules)
    return tuple(modules)


CODE_EVAL_EXTRA_MODULES = parse_extra_safe_modules(
    os.environ.get("CODE_EVAL_EXTRA_MODULES")
)
if CODE_EVAL_EXTRA_MODULES:
    SAFE_MODULES = [*SAFE_MODULES, *CODE_EVAL_EXTRA_MODULES]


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

_BLOCKED_JINJA2_OBJECT_ATTRS = (
    "add_extension",
    "bytecode_cache",
    "code_generator_class",
    "compile",
    "compile_expression",
    "compile_templates",
    "context_class",
    "extensions",
    "get_or_select_template",
    "get_template",
    "import_string",
    "join_path",
    "list_templates",
    "loader",
    "select_template",
    "template_class",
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
def _build_python_sandbox_script(
    user_code: str, input_data: dict, status_fd: int | None = None
) -> str:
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
            "blocked_jinja2_obj": list(_BLOCKED_JINJA2_OBJECT_ATTRS),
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

def _make_status_reporter(fd):
    sent = False
    def report(outcome):
        nonlocal sent
        if sent or fd is None:
            return
        sent = True
        try:
            os.write(fd, json.dumps({{"outcome": outcome}}).encode())
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
    return report

def main():
    report_status = _make_status_reporter({status_fd!r})
    try:
        from RestrictedPython import compile_restricted_exec
        from RestrictedPython.Eval import (
            default_guarded_getattr,
            default_guarded_getitem,
            default_guarded_getiter,
        )
        from RestrictedPython.Guards import guarded_unpack_sequence
    except ImportError:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": "RestrictedPython not installed"}}))
        return

    SAFE_MODULES = {safe_modules_json}
    _PROXY_CFG = json.loads({repr(proxy_config_json)})
    _PROXIED_ROOTS = frozenset({{"numpy", "pandas", "jinja2"}})
    _BLOCKED_NUMPY_OBJ = frozenset(_PROXY_CFG["blocked_numpy_obj"])
    _BLOCKED_PANDAS_OBJ = frozenset(_PROXY_CFG["blocked_pandas_obj"])
    _BLOCKED_JINJA2_OBJ = frozenset(_PROXY_CFG["blocked_jinja2_obj"])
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

    if "jinja2" in SAFE_MODULES:
        try:
            import jinja2 as _real_jinja2
            from jinja2 import sandbox as _real_jinja2_sandbox

            def _reject_unsafe_jinja_kwargs(kwargs):
                for _key in ("loader", "extensions", "bytecode_cache"):
                    if kwargs.get(_key):
                        raise ValueError(
                            f"Jinja2 option '{{_key}}' is not allowed in sandbox"
                        )

            class _SafeSandboxedEnvironment(
                _real_jinja2_sandbox.SandboxedEnvironment
            ):
                def __init__(self, **kwargs):
                    _reject_unsafe_jinja_kwargs(kwargs)
                    kwargs["loader"] = None
                    kwargs["extensions"] = ()
                    kwargs["bytecode_cache"] = None
                    super().__init__(**kwargs)

                def overlay(self, **kwargs):
                    _reject_unsafe_jinja_kwargs(kwargs)
                    kwargs["loader"] = None
                    kwargs["extensions"] = ()
                    kwargs["bytecode_cache"] = None
                    return super().overlay(**kwargs)

                def add_extension(self, extension):
                    raise PermissionError(
                        "Jinja2 extensions are not allowed in sandbox"
                    )

                def compile_templates(self, *args, **kwargs):
                    raise PermissionError(
                        "compile_templates is not allowed in sandbox"
                    )

                def get_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

                def select_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

                def get_or_select_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

            class _SafeImmutableSandboxedEnvironment(
                _real_jinja2_sandbox.ImmutableSandboxedEnvironment
            ):
                def __init__(self, **kwargs):
                    _reject_unsafe_jinja_kwargs(kwargs)
                    kwargs["loader"] = None
                    kwargs["extensions"] = ()
                    kwargs["bytecode_cache"] = None
                    super().__init__(**kwargs)

                def overlay(self, **kwargs):
                    _reject_unsafe_jinja_kwargs(kwargs)
                    kwargs["loader"] = None
                    kwargs["extensions"] = ()
                    kwargs["bytecode_cache"] = None
                    return super().overlay(**kwargs)

                def add_extension(self, extension):
                    raise PermissionError(
                        "Jinja2 extensions are not allowed in sandbox"
                    )

                def compile_templates(self, *args, **kwargs):
                    raise PermissionError(
                        "compile_templates is not allowed in sandbox"
                    )

                def get_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

                def select_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

                def get_or_select_template(self, *args, **kwargs):
                    raise PermissionError(
                        "Template loaders are not allowed in sandbox"
                    )

            _SafeSandboxedEnvironment.__module__ = "jinja2.sandbox"
            _SafeImmutableSandboxedEnvironment.__module__ = "jinja2.sandbox"

            def _safe_jinja_template(source, **kwargs):
                _reject_unsafe_jinja_kwargs(kwargs)
                _env = _SafeSandboxedEnvironment(**kwargs)
                return _env.from_string(source)

            _safe_jinja2_sandbox_attrs = {{
                "SandboxedEnvironment": _SafeSandboxedEnvironment,
                "ImmutableSandboxedEnvironment": _SafeImmutableSandboxedEnvironment,
                "SecurityError": _real_jinja2_sandbox.SecurityError,
            }}
            _safe_jinja2_sandbox = _SafeModuleProxy(
                "jinja2.sandbox", _safe_jinja2_sandbox_attrs
            )
            _PROXIED_MODULES["jinja2.sandbox"] = _safe_jinja2_sandbox

            _safe_jinja2_attrs = {{
                "Environment": _SafeSandboxedEnvironment,
                "SandboxedEnvironment": _SafeSandboxedEnvironment,
                "ImmutableSandboxedEnvironment": _SafeImmutableSandboxedEnvironment,
                "Template": _safe_jinja_template,
                "Undefined": _real_jinja2.Undefined,
                "StrictUndefined": _real_jinja2.StrictUndefined,
                "ChainableUndefined": _real_jinja2.ChainableUndefined,
                "DebugUndefined": _real_jinja2.DebugUndefined,
                "TemplateError": _real_jinja2.TemplateError,
                "TemplateSyntaxError": _real_jinja2.TemplateSyntaxError,
                "UndefinedError": _real_jinja2.UndefinedError,
                "TemplateRuntimeError": _real_jinja2.TemplateRuntimeError,
                "SecurityError": _real_jinja2_sandbox.SecurityError,
                "sandbox": _safe_jinja2_sandbox,
            }}
            _safe_jinja2 = _SafeModuleProxy("jinja2", _safe_jinja2_attrs)
            SAFE_MODULE_MAP["jinja2"] = _safe_jinja2
            _PROXIED_MODULES["jinja2"] = _safe_jinja2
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
        if root == "jinja2" and name in _BLOCKED_JINJA2_OBJ:
            raise AttributeError(
                f"Access to '{{name}}' is not allowed on jinja2 objects"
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
    try:
        input_data = json.loads({repr(input_json)})
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Preparation error: {{e}}"}}))
        return

    try:
        result = compile_restricted_exec(user_code)
    except Exception as e:
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": f"Compilation errors: {{e}}"}}))
        return
    if result.errors:
        report_status("script_error")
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
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Execution error: {{e}}"}}))
        return
    except Exception as e:
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": f"Execution error: {{e}}"}}))
        return

    fn = restricted_globals.get("evaluate") or restricted_globals.get("main")
    if not callable(fn):
        report_status("script_error")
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
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Preparation error: {{e}}"}}))
        return

    try:
        output = fn(**call_args)
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Function error: {{e}}"}}))
        return
    except Exception as e:
        report_status("script_error")
        print(json.dumps({{"status": "error", "data": f"Function error: {{e}}"}}))
        return

    try:
        # Normalize output
        if output is None:
            envelope = json.dumps({{"status": "skip", "data": None}})
            report_status("skip")
            print(envelope)
            return
        if isinstance(output, dict):
            normalized = dict(output)
            if "score" in normalized:
                normalized["result"] = normalized.pop("score")
            json_output = json.dumps(normalized, default=str)
        elif isinstance(output, bool):
            json_output = json.dumps({{"result": float(output), "reason": "Boolean result"}})
        elif isinstance(output, (int, float)):
            json_output = json.dumps({{"result": float(min(max(output, 0), 1)), "reason": "Numeric score"}})
        else:
            json_output = json.dumps({{"result": float(bool(output)), "reason": str(output)}})
        envelope = json.dumps({{"status": "success", "data": json.loads(json_output)}})
        report_status("success")
        print(envelope)
    except MemoryError as e:
        report_status("resource_error")
        print(json.dumps({{"status": "error", "data": f"Function error: {{e}}"}}))
    except Exception as e:
        report_status("wrapper_error")
        print(json.dumps({{"status": "error", "data": f"Serialization error: {{e}}"}}))

if __name__ == "__main__":
    main()
""")


def _build_js_sandbox_single_file(
    user_code: str, input_data: dict, status_fd: int | None = None
) -> str:
    """Build a SINGLE JS file that runs user code inside a scope with no require/process/module.

    Strategy: The file itself has access to require/process (it's a CommonJS module).
    We use that access to read the user code, then execute it inside a Function()
    that does NOT have require/process/module in its closure scope.

    Function() constructor creates a function with ONLY global scope — no local
    closure over require/process/module. Combined with deleting these from global,
    user code cannot access them.
    """
    input_json = json.dumps(input_data, default=str)
    code_json = json.dumps(user_code)
    status_fd_js = "null" if status_fd is None else str(int(status_fd))

    return f"""'use strict';

// ── Phase 1: Capture what we need BEFORE lockdown ──
const _fs = require('fs');
const _write = process.stdout.write.bind(process.stdout);
const _stringify = JSON.stringify;
const _freeze = Object.freeze;
const _defineProperty = Object.defineProperty;
const _getPrototypeOf = Object.getPrototypeOf;
const _statusFd = {status_fd_js};
let _statusSent = false;
const _reportStatus = (outcome) => {{
    if (_statusSent || _statusFd === null) return;
    _statusSent = true;
    try {{
        _fs.writeSync(_statusFd, _stringify({{outcome}}));
    }} catch (e) {{}}
    try {{
        _fs.closeSync(_statusFd);
    }} catch (e) {{}}
}};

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
const userCodeStr = {code_json};
let inputData;
try {{
    inputData = JSON.parse({json.dumps(input_json)});
}} catch (e) {{
    _reportStatus("wrapper_error");
    _write(_stringify({{status: "error", data: "Preparation error: " + (e && e.message ? e.message : String(e))}}));
    inputData = null;
}}

if (inputData !== null) {{
    let sandboxedFn;
    let compiled = true;
    try {{
        // Function() creates code with ONLY global scope — require is not in scope
        // since we deleted it from globalThis above
        sandboxedFn = new Function(
            'inputData',
            '__marker',
            userCodeStr
                + '\\n;if (typeof evaluate === "function") return {{ [__marker]: true, found: true, value: evaluate(inputData) }};'
                + '\\nif (typeof main === "function") return {{ [__marker]: true, found: true, value: main(inputData) }};'
                + '\\nreturn {{ [__marker]: true, found: false }};'
        );
    }} catch (e) {{
        compiled = false;
        _reportStatus("script_error");
        _write(_stringify({{status: "error", data: "Compilation error: " + (e && e.message ? e.message : String(e))}}));
    }}

    if (compiled) {{
        const _MARKER = Symbol('eval_outcome');
        let _outcome;
        let ran = true;
        try {{
            _outcome = sandboxedFn(inputData, _MARKER);
        }} catch (e) {{
            ran = false;
            _reportStatus("script_error");
            _write(_stringify({{status: "error", data: "Runtime error: " + (e && e.message ? e.message : String(e))}}));
        }}

        if (ran) {{
            if (!_outcome || _outcome[_MARKER] !== true || !_outcome.found) {{
                _reportStatus("script_error");
                _write(_stringify({{status: "error", data: "Must define evaluate() or main()"}}));
            }} else {{
                try {{
                    const _result = _outcome.value;
                    if (_result === undefined || _result === null) {{
                        const env = _stringify({{status: "skip", data: null}});
                        _reportStatus("skip");
                        _write(env);
                    }} else {{
                        let normalized = _result;
                        if (typeof _result === 'object' && !Array.isArray(_result) && 'score' in _result) {{
                            normalized = Object.assign({{}}, _result);
                            normalized.result = normalized.score;
                            delete normalized.score;
                        }}
                        const env = _stringify({{status: "success", data: normalized}});
                        _reportStatus("success");
                        _write(env);
                    }}
                }} catch (e) {{
                    _reportStatus("wrapper_error");
                    _write(_stringify({{status: "error", data: "Serialization error: " + (e && e.message ? e.message : String(e))}}));
                }}
            }}
        }}
    }}
}}
"""


# ---------------------------------------------------------------------------
# OS-level resource limits (applied in subprocess preexec_fn)
# ---------------------------------------------------------------------------
def _set_resource_limits(keep_fd: int | None = None):
    """Apply strict resource limits before exec. Called in forked child.

    This runs in the child process BEFORE the user code. It:
    - Caps memory, CPU, file size, processes
    - Closes all file descriptors except stdin/stdout/stderr (and ``keep_fd``)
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
            if fd == keep_fd:
                continue
            try:
                os.close(fd)
            except OSError:
                pass
    except Exception:
        pass

    # Clear ALL environment variables — no secrets leak
    os.environ.clear()


def _read_status_fd(fd: int) -> str:
    # The child has exited. Drain only what it already wrote, even if
    # another writer still has an open descriptor.
    os.set_blocking(fd, False)
    chunks: list[bytes] = []
    remaining = MAX_STATUS_BYTES + 1
    while remaining > 0:
        try:
            data = os.read(fd, remaining)
        except BlockingIOError:
            break
        if not data:
            break
        chunks.append(data)
        remaining -= len(data)
    return b"".join(chunks).decode(errors="replace").strip()


def _parse_child_outcome(status_raw: str) -> tuple[str | None, bool]:
    if not status_raw:
        return None, False
    if len(status_raw) > MAX_STATUS_BYTES:
        return None, True
    try:
        parsed = json.loads(status_raw)
    except ValueError:
        return None, True
    if not isinstance(parsed, dict) or set(parsed) != {"outcome"}:
        return None, True
    outcome = parsed.get("outcome")
    if not isinstance(outcome, str) or outcome not in _VALID_CHILD_OUTCOMES:
        return None, True
    return outcome, False


def _finalize_local_subprocess_result(
    returncode: int,
    stdout: str,
    stderr: str,
    status_raw: str,
    timeout: int,
    language: str,
) -> SandboxResponse:
    # Process/resource status wins over any JSON envelope written to stdout.
    if returncode != 0:
        if returncode in (-signal.SIGKILL, 128 + signal.SIGKILL):
            return SandboxResponse(
                {
                    "status": "error",
                    "data": "Process killed — likely exceeded memory limit (128MB)",
                },
                fault_category=FAULT_CATEGORY_RESOURCE,
                actual_language=language,
            )
        if returncode in (-signal.SIGXCPU, 128 + signal.SIGXCPU):
            return SandboxResponse(
                {"status": "error", "data": f"CPU time limit exceeded ({timeout}s)"},
                fault_category=FAULT_CATEGORY_TIMEOUT,
                actual_language=language,
            )
        prefix = "No output from sandbox" if language == "python" else "No output"
        return SandboxResponse(
            {
                "status": "error",
                "data": f"{prefix}. Exit code: {returncode}. Stderr: {stderr}",
            },
            fault_category=FAULT_CATEGORY_RESOURCE,
            actual_language=language,
        )

    if len(stdout) > MAX_OUTPUT_BYTES:
        data_msg = (
            f"Output too large ({len(stdout)} bytes, max {MAX_OUTPUT_BYTES})"
            if language == "python"
            else f"Output too large ({len(stdout)} bytes)"
        )
        return SandboxResponse(
            {"status": "error", "data": data_msg},
            fault_category=FAULT_CATEGORY_RESOURCE,
            actual_language=language,
        )

    outcome, corrupt = _parse_child_outcome(status_raw)
    if corrupt:
        return SandboxResponse(
            {"status": "error", "data": "Malformed supervisor status"},
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    if not stdout:
        if outcome == "wrapper_error":
            return SandboxResponse(
                {"status": "error", "data": f"Wrapper error. Stderr: {stderr}"},
                fault_category=FAULT_CATEGORY_WRAPPER,
                actual_language=language,
            )
        if outcome == "resource_error":
            return SandboxResponse(
                {
                    "status": "error",
                    "data": f"Resource limit exceeded. Stderr: {stderr}",
                },
                fault_category=FAULT_CATEGORY_RESOURCE,
                actual_language=language,
            )
        prefix = "No output from sandbox" if language == "python" else "No output"
        return SandboxResponse(
            {
                "status": "error",
                "data": f"{prefix}. Exit code: {returncode}. Stderr: {stderr}",
            },
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        prefix = "Invalid JSON from sandbox" if language == "python" else "Invalid JSON"
        return SandboxResponse(
            {"status": "error", "data": f"{prefix}: {stdout[:200]}"},
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    if not isinstance(parsed, dict) or parsed.get("status") not in (
        "success",
        "error",
        "skip",
    ):
        return SandboxResponse(
            {"status": "error", "data": "Invalid result from sandbox"},
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    parsed.pop("fault_category", None)
    parsed.pop("setup_error", None)

    if outcome == "wrapper_error":
        payload = (
            parsed
            if parsed["status"] == "error"
            else {"status": "error", "data": "Wrapper error"}
        )
        return SandboxResponse(
            payload, fault_category=FAULT_CATEGORY_WRAPPER, actual_language=language
        )

    if outcome == "resource_error":
        payload = (
            parsed
            if parsed["status"] == "error"
            else {"status": "error", "data": "Resource limit exceeded"}
        )
        return SandboxResponse(
            payload, fault_category=FAULT_CATEGORY_RESOURCE, actual_language=language
        )

    if parsed["status"] == "success":
        if "data" not in parsed:
            return SandboxResponse(
                {"status": "error", "data": "Invalid result from sandbox"},
                fault_category=FAULT_CATEGORY_MALFORMED,
                actual_language=language,
            )
        if outcome == "success":
            return SandboxResponse(
                parsed, fault_category=FAULT_CATEGORY_NONE, actual_language=language
            )
        if outcome is None:
            return SandboxResponse(
                parsed, fault_category=None, actual_language=language
            )
        return SandboxResponse(
            {"status": "error", "data": "Invalid result from sandbox"},
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    if parsed["status"] == "skip":
        if outcome == "skip":
            return SandboxResponse(
                parsed, fault_category=FAULT_CATEGORY_SCRIPT, actual_language=language
            )
        return SandboxResponse(
            {"status": "error", "data": "Invalid result from sandbox"},
            fault_category=FAULT_CATEGORY_MALFORMED,
            actual_language=language,
        )

    if outcome == "script_error":
        return SandboxResponse(
            parsed, fault_category=FAULT_CATEGORY_SCRIPT, actual_language=language
        )
    return SandboxResponse(
        parsed, fault_category=FAULT_CATEGORY_MALFORMED, actual_language=language
    )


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


def _executor_error(
    language: str,
    message: str,
    error: str,
    *,
    fault_category: str = FAULT_CATEGORY_TRANSPORT,
) -> SandboxResponse:
    logger.warning("code_executor_service_error", language=language, error=error)
    return SandboxResponse(
        {"status": "error", "data": f"Code executor error: {message}"},
        fault_category=fault_category,
        actual_language=language,
    )


def _header_value(resp: Any, name: str) -> str | None:
    headers = getattr(resp, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    raw = getter(name)
    if not isinstance(raw, str):
        return None
    normalized = raw.strip().lower()
    return normalized or None


def _executor_token() -> str:
    return (os.environ.get(CODE_EXECUTOR_TOKEN_ENV) or "").strip()


def _executor_refusal(error: urllib.error.HTTPError) -> str | None:
    """The executor's own error code for a refused call, if it sent one."""
    try:
        body = json.loads(error.read(4096).decode("utf-8"))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        # Unreadable, not UTF-8, or not JSON: not the executor's own refusal.
        return None
    return body.get("error") if isinstance(body, dict) else None


def _token_refusal(language: str, error: urllib.error.HTTPError) -> dict | None:
    """A setup error for an executor that refused the call over its token.

    401 is always the token; a 503 only when the executor says so, since a
    proxy in front of it may answer 503 for other reasons.
    """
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
    code: str, input_data: dict, language: str, timeout: int
) -> dict | None:
    """Call the nsjail code-executor service via HTTP.

    Returns None only when the executor cannot be reached (DNS failure,
    connection refused, no route) or none is configured (empty
    CODE_EXECUTOR_URL). Any answer from it, including an HTTP error, a timeout
    or an unusable body, is returned as a result. Sends CODE_EXECUTOR_API_TOKEN
    as a bearer token; a refusal over it comes back as a setup error.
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
    header_category: str | None = None
    actual_language = language
    try:
        # default=str so non-JSON-native types coming through trace/span column
        # mapping (Decimal from clickhouse-driver, datetime, UUID) serialize
        # cleanly. The eval body still gets a string for those keys, which
        # matches what `str(kwargs.get(...))` already expects in every system eval.
        payload = json.dumps(
            {
                "code": code,
                "input_data": input_data,
                "language": language,
                "timeout": timeout,
            },
            default=str,
        ).encode()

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
        with urllib.request.urlopen(req, timeout=timeout + 10) as resp:
            body = resp.read(MAX_EXECUTOR_RESPONSE_BYTES + 1)
            raw_cat = _header_value(resp, FAULT_CATEGORY_HEADER)
            if raw_cat in VALID_FAULT_CATEGORIES:
                header_category = raw_cat
            raw_lang = _header_value(resp, FAULT_LANGUAGE_HEADER)
            if raw_lang in ("python", "javascript"):
                actual_language = raw_lang
    except urllib.error.HTTPError as e:
        refused = _token_refusal(language, e)
        if refused is not None:
            return refused
        return _executor_error(
            language, f"HTTP {e.code}", str(e), fault_category=FAULT_CATEGORY_TRANSPORT
        )
    except urllib.error.URLError as e:
        if _executor_unreachable(e.reason):
            logger.warning(
                "code_executor_service_unavailable",
                language=language,
                error=str(e.reason),
            )
            return None
        if isinstance(e.reason, TimeoutError):
            return _executor_error(
                language,
                _EXECUTOR_TIMEOUT_REASON,
                str(e.reason),
                fault_category=FAULT_CATEGORY_TIMEOUT,
            )
        return _executor_error(
            language,
            "request failed",
            str(e.reason),
            fault_category=FAULT_CATEGORY_TRANSPORT,
        )
    except TimeoutError as e:
        return _executor_error(
            language,
            _EXECUTOR_TIMEOUT_REASON,
            str(e),
            fault_category=FAULT_CATEGORY_TIMEOUT,
        )
    except Exception as e:
        return _executor_error(
            language, "request failed", str(e), fault_category=FAULT_CATEGORY_TRANSPORT
        )

    if len(body) > MAX_EXECUTOR_RESPONSE_BYTES:
        return _executor_error(
            language,
            "response too large",
            f"{len(body)} bytes",
            fault_category=FAULT_CATEGORY_TRANSPORT,
        )
    try:
        result = json.loads(body.decode())
    except ValueError as e:
        return _executor_error(
            language,
            "invalid response",
            str(e),
            fault_category=FAULT_CATEGORY_MALFORMED,
        )
    if not isinstance(result, dict) or "status" not in result:
        return _executor_error(
            language,
            "invalid response",
            "no status in response",
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    # Never trust a body-supplied fault_category (older executor images pass
    # child stdout through verbatim); only the supervisor HTTP header counts.
    result.pop("fault_category", None)
    status = result.get("status")
    if status == "success":
        if "data" not in result:
            return _executor_error(
                actual_language,
                "invalid response",
                "no data in success response",
                fault_category=FAULT_CATEGORY_MALFORMED,
            )
        if header_category not in (None, FAULT_CATEGORY_NONE):
            return _executor_error(
                actual_language,
                "invalid response",
                "contradictory fault category on success",
                fault_category=FAULT_CATEGORY_MALFORMED,
            )
    elif status in ("error", "skip"):
        if header_category == FAULT_CATEGORY_NONE:
            header_category = FAULT_CATEGORY_MALFORMED
    else:
        return _executor_error(
            actual_language,
            "invalid response",
            "unknown status in response",
            fault_category=FAULT_CATEGORY_MALFORMED,
        )

    logger.info(
        "code_executor_service_used",
        language=actual_language,
        status=status,
    )
    return SandboxResponse(
        result, fault_category=header_category, actual_language=actual_language
    )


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
    code: str, input_data: dict, timeout: int = DEFAULT_TIMEOUT_SECONDS
) -> dict:
    """
    Execute Python code on the nsjail code-executor service.

    Fails closed with ``EGRESS_POLICY_UNAVAILABLE`` when the executor is
    unreachable; local in-worker fallback execution is disabled in production.
    """
    result = _call_executor_service(code, input_data, "python", timeout)
    if result is not None:
        return result
    if not _local_fallback_allowed("python"):
        return SandboxResponse(
            {
                "status": "error",
                "data": EXECUTOR_UNAVAILABLE_MESSAGE,
                "setup_error": True,
                "error_code": "EGRESS_POLICY_UNAVAILABLE",
            },
            fault_category=FAULT_CATEGORY_SETUP,
            actual_language="python",
        )

    status_r, status_w = os.pipe()
    status_w_open = True
    script_path = None

    try:
        script = _build_python_sandbox_script(code, input_data, status_fd=status_w)
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, prefix="sandbox_"
        ) as f:
            f.write(script)
            script_path = f.name

        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    script_path,
                ],  # -I: isolated mode (no user site, no PYTHONPATH)
                capture_output=True,
                text=True,
                timeout=timeout,
                preexec_fn=functools.partial(_set_resource_limits, keep_fd=status_w),
                pass_fds=(status_w,),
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
        finally:
            os.close(status_w)
            status_w_open = False

        status_raw = _read_status_fd(status_r)
        return _finalize_local_subprocess_result(
            proc.returncode,
            proc.stdout.strip(),
            proc.stderr.strip()[:500],
            status_raw,
            timeout,
            "python",
        )

    except subprocess.TimeoutExpired:
        return SandboxResponse(
            {"status": "error", "data": f"Execution timed out ({timeout}s)"},
            fault_category=FAULT_CATEGORY_TIMEOUT,
            actual_language="python",
        )
    except Exception as e:
        logger.error("sandbox_execution_failed", error_type=type(e).__name__)
        return SandboxResponse(
            {"status": "error", "data": f"Sandbox error: {e}"},
            fault_category=FAULT_CATEGORY_WRAPPER,
            actual_language="python",
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path:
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
        return SandboxResponse(
            {
                "status": "error",
                "data": EXECUTOR_UNAVAILABLE_MESSAGE,
                "setup_error": True,
                "error_code": "EGRESS_POLICY_UNAVAILABLE",
            },
            fault_category=FAULT_CATEGORY_SETUP,
            actual_language="javascript",
        )

    # Check if Node.js is available
    node_path = None
    for candidate in ["/usr/local/bin/node", "/usr/bin/node"]:
        if os.path.isfile(candidate):
            node_path = candidate
            break

    if not node_path:
        return SandboxResponse(
            {"status": "error", "data": LOCAL_NO_NODE_MESSAGE, "setup_error": True},
            fault_category=FAULT_CATEGORY_SETUP,
            actual_language="javascript",
        )

    status_r, status_w = os.pipe()
    status_w_open = True
    script_path = None

    try:
        script = _build_js_sandbox_single_file(code, input_data, status_fd=status_w)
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

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                pass_fds=(status_w,),
                env={"PATH": os.path.dirname(node_path)},  # Minimal env — no secrets
                cwd="/tmp",
            )
        finally:
            os.close(status_w)
            status_w_open = False

        status_raw = _read_status_fd(status_r)
        return _finalize_local_subprocess_result(
            proc.returncode,
            proc.stdout.strip(),
            proc.stderr.strip()[:500],
            status_raw,
            timeout,
            "javascript",
        )

    except subprocess.TimeoutExpired:
        return SandboxResponse(
            {
                "status": "error",
                "data": f"JavaScript execution timed out ({timeout}s)",
            },
            fault_category=FAULT_CATEGORY_TIMEOUT,
            actual_language="javascript",
        )
    except Exception as e:
        logger.error("js_sandbox_failed", error_type=type(e).__name__)
        return SandboxResponse(
            {"status": "error", "data": f"JavaScript sandbox error: {e}"},
            fault_category=FAULT_CATEGORY_WRAPPER,
            actual_language="javascript",
        )
    finally:
        if status_w_open:
            os.close(status_w)
        os.close(status_r)
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass
