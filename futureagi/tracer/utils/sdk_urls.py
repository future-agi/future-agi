"""Where an SDK outside the stack sends API calls and spans on this install.

The one source for every in-app SDK hint: the snippets the backend builds, and,
through ``/api/deployment-info/`` and ``/tracer/project/project_sdk_code/``,
the ones the frontend builds. The SDKs default to Future AGI Cloud, so on a
self-hosted install a hint that leaves these out sends API calls, and spans with
their prompts and completions, to api.futureagi.com.

Settings only, so any module can import it without pulling in a view.
"""

from urllib.parse import urlsplit

from django.conf import settings

from tfc.ee_loader import is_cloud_env, is_prod_cloud_env
from tracer.utils.constants import ORG_SELF_HOSTED_URLS

_DEFAULT_CLOUD_API_URL = "https://api.futureagi.com"
_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_API_ONLY_URL_LINES = {
    "Python": 'os.environ["FI_BASE_URL"] = "{api_url}"\n',
    "TypeScript": 'process.env.FI_BASE_URL = "{api_url}";\n',
}


def _without_trailing_slash(url):
    return (url or "").strip().rstrip("/")


def _is_localhost_url(url: str) -> bool:
    if not url:
        return False
    return (urlsplit(url).hostname or "").lower() in _LOCALHOST_HOSTS


def sdk_urls(deployment: str | None = None):
    """This install's API (``FI_API_PUBLIC_URL``, the SDK's FI_BASE_URL) and
    trace collector (``FI_COLLECTOR_PUBLIC_URL``, the SDK's FI_TRACES_URL) as
    ``{"api_url": ..., "traces_url": ...}``, without trailing slashes.

    None on production Future AGI Cloud (US/EU): there the SDK defaults are
    already right. On non-production cloud deployments (such as DEV), returns
    the non-prod API URL and omits ``traces_url`` (set to ``""``) when
    ``FI_COLLECTOR_PUBLIC_URL`` still points to its localhost default."""
    region = settings.CLOUD_DEPLOYMENT if deployment is None else deployment
    if is_prod_cloud_env(region):
        return None
    api_url = _without_trailing_slash(settings.FI_API_PUBLIC_URL)
    traces_url = _without_trailing_slash(settings.FI_COLLECTOR_PUBLIC_URL)
    if is_cloud_env(region):
        if not api_url or api_url == _DEFAULT_CLOUD_API_URL:
            return None
        if _is_localhost_url(traces_url) and not _is_localhost_url(api_url):
            traces_url = ""
    return {
        "api_url": api_url,
        "traces_url": traces_url,
    }


def sdk_api_url():
    """The API URL for a hint that always names one (a curl command, an
    explicit FI_BASE_URL line): this install's off Future AGI Cloud, BASE_URL
    on it."""
    urls = sdk_urls()
    if urls:
        return urls["api_url"]
    return _without_trailing_slash(settings.BASE_URL)


def sdk_base_url_export():
    """A commented ``export FI_BASE_URL=...`` line, ending in a newline, for a
    snippet that only calls the API and lists its keys the same way; empty on
    production Future AGI Cloud."""
    urls = sdk_urls()
    if not urls:
        return ""
    return f'# export FI_BASE_URL="{urls["api_url"]}"\n'


def sdk_url_lines(language):
    """The lines that point a ``language`` ("Python" or "TypeScript") snippet
    at this install's API and optional collector; empty on production Future AGI
    Cloud. The Python lines use ``os.environ``, so the snippet must import ``os``."""
    urls = sdk_urls()
    if not urls:
        return ""
    if not urls["traces_url"]:
        return _API_ONLY_URL_LINES[language].format(api_url=urls["api_url"])
    return ORG_SELF_HOSTED_URLS[language].format(**urls)
