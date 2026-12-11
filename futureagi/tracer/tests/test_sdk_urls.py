"""The one source of the URLs every in-app SDK hint hands out
(tracer.utils.sdk_urls).

Both SDKs default to Future AGI Cloud. On a self-hosted install a hint must name
this install's API (FI_BASE_URL) and trace collector (FI_TRACES_URL); on Cloud
it names neither. No database needed.
"""

import pytest

from tracer.utils.sdk_urls import (
    sdk_api_url,
    sdk_base_url_export,
    sdk_url_lines,
    sdk_urls,
)
from tracer.views.project import sdk_key_snippets

API = "https://fi.acme.test"
COLLECTOR = "https://otlp.acme.test"


@pytest.fixture
def self_hosted(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.BASE_URL = "http://localhost:8000"
    settings.FI_API_PUBLIC_URL = API
    settings.FI_COLLECTOR_PUBLIC_URL = COLLECTOR


@pytest.fixture
def cloud(settings):
    settings.CLOUD_DEPLOYMENT = "US"
    settings.BASE_URL = "https://api.futureagi.com"
    settings.FI_API_PUBLIC_URL = "https://api.futureagi.com"
    # Its default on Cloud too, where no SDK should be told to use it.
    settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"


@pytest.mark.unit
class TestSdkUrls:
    def test_self_hosted_names_the_install_api_and_collector(self, self_hosted):
        assert sdk_urls() == {"api_url": API, "traces_url": COLLECTOR}

    def test_the_api_url_is_the_public_one_not_base_url(self, self_hosted):
        """BASE_URL keeps its in-container default; the SDK needs the public URL."""
        assert sdk_urls()["api_url"] != "http://localhost:8000"
        assert sdk_api_url() == API

    def test_strips_trailing_slashes_and_whitespace(self, self_hosted, settings):
        settings.FI_API_PUBLIC_URL = f" {API}/ "
        settings.FI_COLLECTOR_PUBLIC_URL = f"{COLLECTOR}//"

        assert sdk_urls() == {"api_url": API, "traces_url": COLLECTOR}

    @pytest.mark.parametrize("deployment", ["", "false", "self-hosted"])
    def test_only_a_cloud_region_counts_as_cloud(
        self, self_hosted, settings, deployment
    ):
        settings.CLOUD_DEPLOYMENT = deployment

        assert sdk_urls() == {"api_url": API, "traces_url": COLLECTOR}

    @pytest.mark.parametrize("deployment", ["US", " eu "])
    def test_cloud_leaves_the_sdk_defaults(self, cloud, settings, deployment):
        settings.CLOUD_DEPLOYMENT = deployment

        assert sdk_urls() is None
        assert sdk_base_url_export() == ""
        for language in ("Python", "TypeScript"):
            assert sdk_url_lines(language) == ""

    def test_a_hint_that_always_names_the_api_uses_base_url_on_cloud(
        self, cloud, settings
    ):
        settings.BASE_URL = "https://api.futureagi.com/"

        assert sdk_api_url() == "https://api.futureagi.com"

    def test_non_prod_cloud_exposes_api_url_and_drops_localhost_collector(
        self, cloud, settings
    ):
        settings.CLOUD_DEPLOYMENT = "DEV"
        settings.FI_API_PUBLIC_URL = "https://dev.api.futureagi.com/"
        settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

        assert sdk_urls() == {
            "api_url": "https://dev.api.futureagi.com",
            "traces_url": "",
        }
        assert sdk_api_url() == "https://dev.api.futureagi.com"
        assert (
            sdk_base_url_export()
            == '# export FI_BASE_URL="https://dev.api.futureagi.com"\n'
        )
        assert (
            sdk_url_lines("Python")
            == 'os.environ["FI_BASE_URL"] = "https://dev.api.futureagi.com"\n'
        )
        assert (
            sdk_url_lines("TypeScript")
            == 'process.env.FI_BASE_URL = "https://dev.api.futureagi.com";\n'
        )

    def test_non_prod_cloud_keeps_explicit_public_collector(self, cloud, settings):
        settings.CLOUD_DEPLOYMENT = "DEV"
        settings.FI_API_PUBLIC_URL = "https://dev.api.futureagi.com"
        settings.FI_COLLECTOR_PUBLIC_URL = "https://dev-otel.futureagi.com/"

        assert sdk_urls() == {
            "api_url": "https://dev.api.futureagi.com",
            "traces_url": "https://dev-otel.futureagi.com",
        }
        assert "FI_TRACES_URL" in sdk_url_lines("Python")

    def test_non_prod_cloud_with_prod_api_url_uses_sdk_defaults(self, cloud, settings):
        settings.CLOUD_DEPLOYMENT = "DEV"
        settings.FI_API_PUBLIC_URL = "https://api.futureagi.com"
        settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

        assert sdk_urls() is None

    def test_local_dev_keeps_both_localhost_urls(self, cloud, settings):
        settings.CLOUD_DEPLOYMENT = "DEV"
        settings.FI_API_PUBLIC_URL = "http://localhost:8000"
        settings.FI_COLLECTOR_PUBLIC_URL = "http://localhost:4318"

        assert sdk_urls() == {
            "api_url": "http://localhost:8000",
            "traces_url": "http://localhost:4318",
        }

    def test_serializer_accepts_blank_traces_url_and_requires_api_url(self):
        from tfc.utils.api_serializers import SdkUrlsSerializer

        valid = SdkUrlsSerializer(
            data={"api_url": "https://dev.api.futureagi.com", "traces_url": ""}
        )
        assert valid.is_valid(), valid.errors

        missing_api = SdkUrlsSerializer(data={"api_url": "", "traces_url": ""})
        assert not missing_api.is_valid()
        assert "api_url" in missing_api.errors


@pytest.mark.unit
class TestSdkUrlSnippets:
    def test_the_commented_export_names_the_install_api(self, self_hosted):
        assert sdk_base_url_export() == f'# export FI_BASE_URL="{API}"\n'

    def test_url_lines_point_both_sdks_at_the_install(self, self_hosted):
        python = sdk_url_lines("Python")
        typescript = sdk_url_lines("TypeScript")

        assert f'os.environ["FI_BASE_URL"] = "{API}"' in python
        assert f'os.environ["FI_TRACES_URL"] = "{COLLECTOR}"' in python
        assert f'process.env.FI_BASE_URL = "{API}";' in typescript
        assert f'process.env.FI_TRACES_URL = "{COLLECTOR}";' in typescript

    def test_the_keys_snippet_takes_its_urls_from_the_helper(self, self_hosted):
        snippets = sdk_key_snippets()

        for language in ("Python", "TypeScript"):
            assert snippets[language].endswith(sdk_url_lines(language))
