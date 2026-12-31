import importlib.util
import os


def has_ee(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def is_missing_ee(exc: ImportError) -> bool:
    """Whether an import failed in ee/ itself, not on a package that ee/ uses.

    An error that names no module counts as ee/.
    """
    return (exc.name or "ee").partition(".")[0] == "ee"


# Where the Temporal worker loads Future AGI Cloud's usage hooks from, the
# legacy EE location last (tfc/temporal/common/registry.py). They ship the
# UsageConsumerWorkflow, the consumer of the usage:events Redis stream.
USAGE_TEMPORAL_MODULES = ("ee.cloud.temporal", "ee.usage.temporal")


def usage_event_consumer_available() -> bool:
    """Whether this code ships the consumer of the usage:events Redis stream."""
    return any(has_ee(module) for module in USAGE_TEMPORAL_MODULES)


# The CLOUD_DEPLOYMENT values of Future AGI Cloud's regions.
CLOUD_DEPLOYMENTS = ("US", "EU", "DEV")
# Production Cloud regions where SDK defaults already point to Future AGI Cloud.
PROD_CLOUD_DEPLOYMENTS = ("US", "EU")


def is_cloud_env(deployment: str | None = None) -> bool:
    """Whether CLOUD_DEPLOYMENT names a Future AGI Cloud region, in any case
    and with surrounding whitespace ignored.

    ``deployment`` defaults to the environment variable; runtime code passes
    ``settings.CLOUD_DEPLOYMENT``. Any other value, "false" included, means a
    self-hosted install.
    """
    if deployment is None:
        deployment = os.environ.get("CLOUD_DEPLOYMENT", "")
    return deployment.strip().upper() in CLOUD_DEPLOYMENTS


def is_prod_cloud_env(deployment: str | None = None) -> bool:
    """Whether CLOUD_DEPLOYMENT names a production Future AGI Cloud region."""
    if deployment is None:
        deployment = os.environ.get("CLOUD_DEPLOYMENT", "")
    return deployment.strip().upper() in PROD_CLOUD_DEPLOYMENTS


def api_schema_public(environ=None) -> bool:
    """``API_SCHEMA_PUBLIC``: serve the API schema without signing in. On by
    default for self-hosted installs, off on Future AGI Cloud."""
    environ = os.environ if environ is None else environ
    default = "false" if is_cloud_env(environ.get("CLOUD_DEPLOYMENT", "")) else "true"
    return environ.get("API_SCHEMA_PUBLIC", default).strip().lower() in (
        "true",
        "1",
        "yes",
    )


def feature_flag_setting(name: str, environ=None, *, default: bool = True) -> bool:
    """Read an on/off feature-flag environment variable.

    Unset or blank values use ``default``. Any non-empty value is on only when
    it is ``on``, ``true`` or ``1`` (any case, surrounding whitespace ignored).
    """
    environ = os.environ if environ is None else environ
    raw = environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("on", "true", "1")


def topics_explore_setting(environ=None) -> bool:
    """``TOPICS_EXPLORE``: the Topics explore reads. On by default; set to
    ``off`` (or ``false``, ``0``) to disable."""
    return feature_flag_setting("TOPICS_EXPLORE", environ, default=True)


def _is_oss_mode() -> bool:
    """Env-var-based OSS detection for use during Django settings load.

    Mirrors ee.usage.deployment.DeploymentMode precedence but doesn't go
    through django.conf.settings (which isn't fully populated while
    settings.py is still executing). Runtime code should use
    DeploymentMode.is_oss() when that module is available. This also lets
    package-loading fallbacks distinguish OSS from an incomplete EE install.
    """
    if is_cloud_env():
        return False
    if os.environ.get("EE_LICENSE_KEY", ""):
        return False
    return True


def ee_feature_enabled(module: str) -> bool:
    """True iff an EE feature module should be wired up.

    Requires both:
      - module is importable (code present on disk), and
      - deployment is not OSS (env vars indicate EE or Cloud).

    `ee.usage` itself is exempt — it provides DeploymentMode, so it's gated
    on presence only via `has_ee("ee.usage")`.
    """
    return has_ee(module) and not _is_oss_mode()
