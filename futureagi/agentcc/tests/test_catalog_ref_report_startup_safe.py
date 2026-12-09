"""The catalog_ref report's counts run on hosted deployments and stay read-only.

The mutation-free startup guard (guarded_management_command, model_hub/apps.py)
admits exactly `agentcc_check_catalog_refs --counts-only`, like the closed
`replace_unedited_demo_rows --dry-run` form; the form that lists org and server
ids, or any other argument, stays refused. The command is not added to
STARTUP_SAFE_MANAGEMENT_COMMANDS, whose exact set is pinned here. The report
runs in one read-only transaction, so a write inside it fails.
"""

import io

import pytest
from django.core.management import call_command
from django.db.models import F
from django.db.utils import DatabaseError

from agentcc.management.commands import agentcc_check_catalog_refs as report
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.tests import test_catalog_ref_census_gaps as _census_gaps
from model_hub.apps import STARTUP_SAFE_MANAGEMENT_COMMANDS, guarded_management_command

# Shared fixtures, bound by name so pytest finds them in this module.
census = _census_gaps.census

COMMAND = "agentcc_check_catalog_refs"
LAUNCHERS = (["manage.py"], ["python", "-m", "django"], ["django-admin"])
EXPECTED_STARTUP_SAFE = frozenset(
    {
        "changepassword",
        "check",
        "collectstatic",
        "count_eval_version_org_stamps",
        "count_partner_phone_target_agents",
        "count_platform_value_configs",
        "create_user",
        "createsuperuser",
        "deployment_status",
        "generate_swagger",
        "grpcrunaioserver",
        "omega_hub_maintainer",
        "omega_rollout",
        "provision_sql_reader",
        "provision_sql_service",
        "reset_password",
        "runserver",
        "showmigrations",
        "sqlmigrate",
        "start_temporal_worker",
    }
)


@pytest.mark.parametrize("launcher", LAUNCHERS)
def test_the_counts_only_form_is_admitted_at_startup(launcher):
    assert guarded_management_command([*launcher, COMMAND, "--counts-only"]) is None


@pytest.mark.parametrize("launcher", LAUNCHERS)
@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--counts-only", "--verbosity", "2"],
        ["--verbosity", "2", "--counts-only"],
        ["--counts-only", "--counts-only"],
        ["--settings", "x"],
    ],
)
def test_every_other_form_is_refused_at_startup(launcher, args):
    assert guarded_management_command([*launcher, COMMAND, *args]) == COMMAND


def test_the_report_is_not_in_the_startup_safe_list_whose_set_is_pinned():
    assert COMMAND not in STARTUP_SAFE_MANAGEMENT_COMMANDS
    assert STARTUP_SAFE_MANAGEMENT_COMMANDS == EXPECTED_STARTUP_SAFE


def test_the_report_runs_read_only_and_a_write_inside_it_fails(census, monkeypatch):
    counted = report._census

    def census_that_writes(chain):
        AgentccOrgConfig._base_manager.filter(pk=chain[0].pk).update(
            change_description=F("change_description")
        )
        return counted(chain)

    monkeypatch.setattr(report, "_census", census_that_writes)
    with pytest.raises(DatabaseError, match="read-only transaction"):
        call_command(COMMAND, "--counts-only", stdout=io.StringIO())
