"""Settings that settings.py derives from the environment at load time.

Each case loads the settings module in a fresh interpreter with the variable
set, since the value is fixed once the module has been imported.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

BACKEND = Path(__file__).resolve().parents[2]


def _load_settings(names, **env):
    """Load the settings with ``env``; the last stdout line has ``names``."""
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, os; "
            "s = importlib.import_module(os.environ['DJANGO_SETTINGS_MODULE']); "
            f"print(*(getattr(s, n) for n in {list(names)!r}))",
        ],
        env={**os.environ, **env},
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )


# The browser origins the API accepts (tfc.utils.cors_defaults), as the settings
# put them together with CORS_RESTRICT_TO_UI on. In a local install behind a TLS
# proxy a bare APP_URL reads as http, while the browser sends https: neither may
# lock the UI out.
def _load_cors(**env):
    loaded = _load_settings(
        [
            "CORS_ALLOW_ALL_ORIGINS",
            "CORS_ALLOWED_ORIGINS",
            "CORS_ALLOWED_ORIGIN_REGEXES",
            "CORS_ORIGIN_REGEX_WHITELIST",
        ],
        **{
            "DJANGO_SETTINGS_MODULE": "tfc.settings.settings",
            "ENV_TYPE": "local",
            "APP_URL": "",
            "FRONTEND_URL": "",
            "BASE_URL": "https://api.example.com",
            "CORS_ALLOWED_ORIGINS": "",
            "CORS_ALLOWED_ORIGIN_REGEXES": "",
            "CORS_RESTRICT_TO_UI": "true",
            "EXTRA_CSRF_ORIGINS": "",
            **env,
        },
    )
    assert loaded.returncode == 0, loaded.stderr
    return loaded.stdout.splitlines()[-1]


def test_a_bare_app_url_and_extra_origins_are_allowed_origins():
    line = _load_cors(
        APP_URL="app.example.com",
        EXTRA_CSRF_ORIGINS="https://second.example.com, https://*.preview.example.com",
    )
    assert line.startswith("False ")
    for origin in (
        "https://app.example.com",
        "http://app.example.com",
        "https://second.example.com",
        "https://api.example.com",
    ):
        assert f"'{origin}'" in line
    # The wildcard is a regex in both names of the list, never a listed origin.
    assert line.count("preview") == 2
    assert "*.preview" not in line


def test_an_https_app_url_does_not_allow_http():
    line = _load_cors(APP_URL="https://app.example.com")
    assert "'https://app.example.com'" in line
    assert "'http://app.example.com'" not in line


def test_an_http_app_url_also_allows_https():
    # Behind a TLS proxy the browser sends https; v1.68 signed in there.
    line = _load_cors(APP_URL="http://app.example.com")
    assert "'http://app.example.com'" in line
    assert "'https://app.example.com'" in line


def test_explicit_origins_are_not_widened_by_trusted_ones():
    line = _load_cors(
        APP_URL="app.example.com",
        CORS_ALLOWED_ORIGINS="https://ui.example.com",
        EXTRA_CSRF_ORIGINS="https://second.example.com,https://*.preview.example.com",
    )
    assert line == "False ['https://ui.example.com'] [] []"


def test_a_loopback_app_url_still_allows_any_origin():
    line = _load_cors(
        APP_URL="localhost:3000", EXTRA_CSRF_ORIGINS="https://*.example.com"
    )
    assert line == "True [] [] []"


# USAGE_EVENTS_MAX_LEN, the cap on the usage:events billing stream, is read
# as fi-collector reads it (cmd/fi-collector/main.go): blank is the default,
# and zero, a negative number or text refuses to start. 0 would trim events
# the consumer has not read yet, and a negative cap makes every XADD fail,
# which the emitter only logs.


@pytest.mark.parametrize("value", ["", " "])
def test_unset_usage_stream_cap_is_one_million(value):
    loaded = _load_settings(["USAGE_EVENTS_MAX_LEN"], USAGE_EVENTS_MAX_LEN=value)
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "1000000"


def test_a_positive_usage_stream_cap_is_used():
    loaded = _load_settings(["USAGE_EVENTS_MAX_LEN"], USAGE_EVENTS_MAX_LEN="250000")
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "250000"


@pytest.mark.parametrize("value", ["0", "-1", "lots"])
def test_any_other_usage_stream_cap_refuses_to_load(value):
    loaded = _load_settings(["USAGE_EVENTS_MAX_LEN"], USAGE_EVENTS_MAX_LEN=value)
    assert loaded.returncode != 0
    assert "ImproperlyConfigured: USAGE_EVENTS_MAX_LEN must be" in loaded.stderr


# SKILLS_MAX_*: the Skills content bounds a self-hosted deployment may tune.
# Blank keeps today's bound; a value outside its range refuses to start, as
# does a file bound above the version bound or a version bound above the ZIP
# bound. env_int's parsing of text and negatives is tested in test_env.py.
_SKILLS_LIMITS = {
    "SKILLS_MAX_FILES": (1, 1000),
    "SKILLS_MAX_FILE_BYTES": (1024, 8 * 1024 * 1024),
    "SKILLS_MAX_VERSION_BYTES": (64 * 1024, 8 * 1024 * 1024),
    "SKILLS_MAX_ZIP_BYTES": (1024 * 1024, 25 * 1024 * 1024),
    "SKILLS_MAX_IMPORT_SKILLS": (1, 100),
    "SKILLS_MAX_TAGS": (1, 100),
}


@pytest.mark.parametrize("value", ["", " "])
def test_blank_skills_limits_are_the_defaults(value):
    loaded = _load_settings(
        list(_SKILLS_LIMITS), **dict.fromkeys(_SKILLS_LIMITS, value)
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "200 524288 2097152 10485760 50 20"


def test_skills_limits_at_the_top_of_their_range_are_used():
    env = {name: str(maximum) for name, (_, maximum) in _SKILLS_LIMITS.items()}
    loaded = _load_settings(list(env), **env)
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == " ".join(env.values())


# One interpreter per name; the message pins both ends of the range.
@pytest.mark.parametrize("name", list(_SKILLS_LIMITS))
def test_a_skills_limit_above_its_range_refuses_to_load(name):
    minimum, maximum = _SKILLS_LIMITS[name]
    loaded = _load_settings([name], **{name: str(maximum + 1)})
    assert loaded.returncode != 0
    assert (
        f"ImproperlyConfigured: {name} must be between {minimum} and {maximum}"
        in loaded.stderr
    )


@pytest.mark.parametrize(
    "env, name",
    [
        (
            {"SKILLS_MAX_FILE_BYTES": "1048576", "SKILLS_MAX_VERSION_BYTES": "524288"},
            "SKILLS_MAX_FILE_BYTES",
        ),
        (
            {"SKILLS_MAX_VERSION_BYTES": "2097152", "SKILLS_MAX_ZIP_BYTES": "1048576"},
            "SKILLS_MAX_VERSION_BYTES",
        ),
    ],
)
def test_skills_limits_that_cannot_hold_each_other_refuse_to_load(env, name):
    loaded = _load_settings([name], **env)
    assert loaded.returncode != 0
    assert f"ImproperlyConfigured: {name} must be at most" in loaded.stderr


# FRONTEND_BASE_URL: the UI that links leaving the app point at (annotation
# digests and discussions, rule-run emails, the MCP OAuth consent page).


@pytest.mark.parametrize(
    "frontend_url, expected",
    [
        ("https://ui.example.com/", "https://ui.example.com"),
        # Compose passes an unset variable through as empty.
        ("", "http://app.example.com"),
        (" ", "http://app.example.com"),
    ],
)
def test_frontend_url_wins_over_app_url(frontend_url, expected):
    loaded = _load_settings(
        ["FRONTEND_BASE_URL"],
        FRONTEND_URL=frontend_url,
        APP_URL="http://app.example.com",
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == expected


# Only a Future AGI Cloud region (US, EU, DEV) is Cloud. Any other non-empty
# CLOUD_DEPLOYMENT is a self-hosted install: it must not force reCAPTCHA on
# (every login would be rejected without a key) nor select the Redis channel
# layer for a single web process.


@pytest.mark.parametrize(
    "deployment, recaptcha, channel_layer",
    [
        ("", "False", "memory"),
        ("false", "False", "memory"),
        ("self-hosted", "False", "memory"),
        ("US", "True", "redis"),
    ],
)
def test_only_a_cloud_region_turns_on_cloud_defaults(
    deployment, recaptcha, channel_layer
):
    loaded = _load_settings(
        ["RECAPTCHA_ENABLED", "CHANNEL_LAYER_BACKEND"],
        CLOUD_DEPLOYMENT=deployment,
        ENV_TYPE="production",
        SECRET_KEY="settings-env-test-" + "k" * 40,
        RECAPTCHA_ENABLED="",
        RECAPTCHA_SECRET_KEY="",
        CHANNEL_LAYER_BACKEND="",
        REDIS_URL="",
        CHANNEL_REDIS_URL="",
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == f"{recaptcha} {channel_layer}"


def test_auto_channel_layer_picks_redis_when_redis_url_configured():
    loaded_redis = _load_settings(
        ["CHANNEL_LAYER_BACKEND"],
        CLOUD_DEPLOYMENT="",
        ENV_TYPE="production",
        SECRET_KEY="settings-env-test-" + "k" * 40,
        CHANNEL_LAYER_BACKEND="",
        REDIS_URL="redis://localhost:6379/0",
    )
    assert loaded_redis.returncode == 0, loaded_redis.stderr
    assert loaded_redis.stdout.splitlines()[-1] == "redis"

    loaded_memory = _load_settings(
        ["CHANNEL_LAYER_BACKEND"],
        CLOUD_DEPLOYMENT="",
        ENV_TYPE="production",
        SECRET_KEY="settings-env-test-" + "k" * 40,
        CHANNEL_LAYER_BACKEND="memory",
        REDIS_URL="redis://localhost:6379/0",
    )
    assert loaded_memory.returncode == 0, loaded_memory.stderr
    assert loaded_memory.stdout.splitlines()[-1] == "memory"


# Celery beat schedules a daily celery.backend_cleanup task while results expire
# and the backend cannot expire them itself, as django-db cannot. No worker can
# run it from the in-process memory:// broker, so beat must not schedule it there.
_BROKERS = ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL")


@pytest.mark.parametrize(
    "brokers, entries",
    [
        ({"CELERY_BROKER_URL": "memory://"}, "[]"),
        ({"CELERY_BROKER_URL": "amqp://u:p@mq:5672//"}, "['celery.backend_cleanup']"),
        (dict.fromkeys(_BROKERS[1:], "amqp://mq//"), "['celery.backend_cleanup']"),
    ],
)
def test_beat_schedules_result_cleanup_only_with_a_real_broker(brokers, entries):
    env = {k: v for k, v in os.environ.items() if k not in _BROKERS}
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, os; from celery import Celery; "
            "from celery.beat import Scheduler; "
            "s = importlib.import_module(os.environ['DJANGO_SETTINGS_MODULE']); "
            # A stand-in backend that, like django-db, cannot expire results.
            "s.CELERY_RESULT_BACKEND = 'disabled'; "
            "app = Celery(set_as_current=False); "
            "app.config_from_object(s, namespace='CELERY'); "
            "beat = Scheduler(app, lazy=True); beat.install_default_entries({}); "
            "print(sorted(beat.schedule))",
        ],
        env={**env, "CELERY_RESULT_BACKEND": "disabled", **brokers},
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == entries


# RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF: orgs created at or after it see only
# Environments in Simulate. Unset means the first release with the restriction,
# so self-hosted installs get it too; blank means no org is restricted, and a
# value that is not a date-time refuses to start rather than silently
# restricting nobody.


def test_unset_simulate_cutoff_is_the_first_release_with_it(monkeypatch):
    monkeypatch.delenv("RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF", raising=False)
    loaded = _load_settings(["RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF"])
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "2026-10-28 00:00:00+00:00"


@pytest.mark.parametrize("value", ["", " "])
def test_blank_simulate_cutoff_restricts_nobody(value):
    loaded = _load_settings(
        ["RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF"],
        RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF=value,
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "None"


def test_a_simulate_cutoff_is_read_as_an_aware_date_time():
    loaded = _load_settings(
        ["RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF"],
        RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF="2026-10-14T18:00:00+05:30",
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "2026-10-14 18:00:00+05:30"


def test_a_simulate_cutoff_that_is_not_a_date_time_refuses_to_load():
    loaded = _load_settings(
        ["RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF"],
        RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF="tomorrow",
    )
    assert loaded.returncode != 0
    assert (
        "ImproperlyConfigured: RESTRICT_SIMULATE_TO_ENVIRONMENTS_CUTOFF must be"
        in loaded.stderr
    )


# EVAL_BLOCK_EMAILS_ENABLED: emails about continuous evals blocked by plan limits
# go out only when an operator turns them on.


def test_eval_block_emails_are_off_when_unset(monkeypatch):
    monkeypatch.delenv("EVAL_BLOCK_EMAILS_ENABLED", raising=False)
    loaded = _load_settings(["EVAL_BLOCK_EMAILS_ENABLED"])
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "False"


@pytest.mark.parametrize("value, expected", [("", "False"), ("True", "True")])
def test_eval_block_emails_follow_the_switch(value, expected):
    loaded = _load_settings(
        ["EVAL_BLOCK_EMAILS_ENABLED"], EVAL_BLOCK_EMAILS_ENABLED=value
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == expected


# SAML_LOGIN_ENABLED is the SAML kill switch. Production settings (not the test
# settings, which force it on) must keep tenant-scoped SAML on when the
# variable is unset or blank, honour an explicit off, and refuse a value that
# is neither, so a typo cannot silently leave the switch in either state.


def _load_production_saml_switch(**env):
    environ = {k: v for k, v in os.environ.items() if k != "SAML_LOGIN_ENABLED"}
    environ.update(env, DJANGO_SETTINGS_MODULE="tfc.settings.settings")
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib; "
            "s = importlib.import_module('tfc.settings.settings'); "
            "print(s.SAML_LOGIN_ENABLED)",
        ],
        env=environ,
        cwd=BACKEND,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_saml_login_is_on_when_the_switch_is_unset():
    loaded = _load_production_saml_switch()
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "True"


@pytest.mark.parametrize("value", ["", " ", "true", "1", "Yes", "on"])
def test_saml_login_is_on_for_blank_or_true(value):
    loaded = _load_production_saml_switch(SAML_LOGIN_ENABLED=value)
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "True"


@pytest.mark.parametrize("value", ["false", "0", "No", "off"])
def test_saml_login_is_off_when_switched_off(value):
    loaded = _load_production_saml_switch(SAML_LOGIN_ENABLED=value)
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "False"


@pytest.mark.parametrize("value", ["flase", "disabled"])
def test_an_unreadable_saml_switch_refuses_to_load(value):
    loaded = _load_production_saml_switch(SAML_LOGIN_ENABLED=value)
    assert loaded.returncode != 0
    assert "SAML_LOGIN_ENABLED" in loaded.stderr


# SSO_LEGACY_TOKEN_REDIRECT_ENABLED: on for the release that brings one-time
# sign-in codes, so pages loaded before it can finish a sign-in.


@pytest.mark.parametrize(
    ("value", "expected"), [("", "True"), ("true", "True"), ("false", "False")]
)
def test_the_old_sign_in_redirect_is_on_until_switched_off(value, expected):
    loaded = _load_settings(
        ["SSO_LEGACY_TOKEN_REDIRECT_ENABLED"], SSO_LEGACY_TOKEN_REDIRECT_ENABLED=value
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == expected


_ATTACHMENT_NUMBERS = {
    "FI_ATTACHMENTS_TRANSFER_SECONDS": (120, 30),
    "FI_ATTACHMENTS_IMPORT_BYTES_PER_SECOND": (8388608, 4096),
    "FI_ATTACHMENTS_IMPORT_GLOBAL_PERCENT": (50, 75),
    "FI_ATTACHMENTS_BIND_LOOKBACK_HOURS": (48, 96),
    "FI_ATTACHMENTS_AUDIT_RETENTION_DAYS": (400, 420),
    "FI_ATTACHMENTS_ORPHAN_GRACE_HOURS": (24, 72),
}


@pytest.mark.parametrize("enabled", [False, True])
def test_attachment_numbers_from_production_settings(enabled):
    values = {
        name: str(configured) if enabled else "invalid"
        for name, (_, configured) in _ATTACHMENT_NUMBERS.items()
    }
    loaded = _load_settings(
        _ATTACHMENT_NUMBERS,
        DJANGO_SETTINGS_MODULE="tfc.settings.settings",
        FI_ATTACHMENTS_ENABLED=str(enabled).lower(),
        FI_ATTACHMENTS_BINDING_ACCESS="not-json",
        **values,
    )
    assert loaded.returncode == 0, loaded.stderr
    expected = [pair[int(enabled)] for pair in _ATTACHMENT_NUMBERS.values()]
    assert list(map(int, loaded.stdout.splitlines()[-1].split())) == expected


@pytest.mark.parametrize(
    ("name", "invalid"),
    [
        ("FI_ATTACHMENTS_TRANSFER_SECONDS", "invalid"),
        ("FI_ATTACHMENTS_IMPORT_BYTES_PER_SECOND", "0"),
        ("FI_ATTACHMENTS_IMPORT_GLOBAL_PERCENT", "101"),
        ("FI_ATTACHMENTS_BIND_LOOKBACK_HOURS", "876001"),
        ("FI_ATTACHMENTS_AUDIT_RETENTION_DAYS", "36501"),
        ("FI_ATTACHMENTS_ORPHAN_GRACE_HOURS", "0"),
    ],
)
def test_invalid_enabled_attachment_number_refuses_startup(name, invalid):
    loaded = _load_settings(
        [name],
        DJANGO_SETTINGS_MODULE="tfc.settings.settings",
        FI_ATTACHMENTS_ENABLED="true",
        **{name: invalid},
    )
    assert loaded.returncode != 0
    assert f"{name} must be" in loaded.stderr


# SKILLS_LOAD_VIA_DENYLIST is the B7 kill switch for skill loads: "*" or a
# workspace UUID mapped to fi.skill.load.via values every reader drops. Blank
# denies nothing. Anything unreadable refuses to start, so a typo cannot
# silently leave a bad emitter's loads in every verdict.

_WORKSPACE = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"


@pytest.mark.parametrize("value", ["", " ", "{}"])
def test_unset_load_via_denylist_is_empty(value):
    loaded = _load_settings(
        ["SKILLS_LOAD_VIA_DENYLIST"], SKILLS_LOAD_VIA_DENYLIST=value
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "{}"


def test_load_via_denylist_normalises_workspace_ids_and_values():
    loaded = _load_settings(
        ["SKILLS_LOAD_VIA_DENYLIST"],
        SKILLS_LOAD_VIA_DENYLIST=json.dumps(
            {_WORKSPACE: ["lock", "host.codex", "lock"], "*": ["explicit"]}
        ),
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == (
        "{'*': ('explicit',), "
        "'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa': ('host.codex', 'lock')}"
    )


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        "[]",
        '{"*": "host.codex"}',
        '{"*": ["host.cursor"]}',
        '{"*": [1]}',
        '{"team": ["lock"]}',
        '{"*": ["lock"], "*": ["explicit"]}',
        f'{{"{_WORKSPACE}": ["lock"], "{_WORKSPACE.lower()}": ["explicit"]}}',
    ],
)
def test_invalid_load_via_denylist_refuses_to_load(value):
    loaded = _load_settings(
        ["SKILLS_LOAD_VIA_DENYLIST"], SKILLS_LOAD_VIA_DENYLIST=value
    )
    assert loaded.returncode != 0
    assert "ImproperlyConfigured: SKILLS_LOAD_VIA_DENYLIST must be" in loaded.stderr


def test_mails_about_blocked_evals_are_off_when_unset(monkeypatch):
    monkeypatch.delenv("EVAL_BLOCK_EMAILS_ENABLED", raising=False)
    loaded = _load_settings(["EVAL_BLOCK_EMAILS_ENABLED"])
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == "False"


@pytest.mark.parametrize("value, expected", [("", "False"), ("True", "True")])
def test_mails_about_blocked_evals_follow_the_switch(value, expected):
    loaded = _load_settings(
        ["EVAL_BLOCK_EMAILS_ENABLED"], EVAL_BLOCK_EMAILS_ENABLED=value
    )
    assert loaded.returncode == 0, loaded.stderr
    assert loaded.stdout.splitlines()[-1] == expected
