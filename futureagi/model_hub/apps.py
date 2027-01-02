import os
import uuid

import structlog
from django.apps import AppConfig
from django.db.models.signals import post_migrate

from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

STARTUP_SAFE_MANAGEMENT_COMMANDS = frozenset(
    {
        "check",
        # Pricing V2 go-live environment and Stripe read-only check; writes nothing.
        "check_billing_v2_env",
        # Compares free amounts and price lists of negotiated plans; writes nothing.
        "audit_custom_pricing_integrity",
        # Temporal health sentinel: reads queues and schedules, reports to Slack.
        "check_temporal_health",
        # Read-only deployment summary (mode, Stripe key mode, webhook signing
        # secret status); reads settings and the environment, writes nothing.
        "deployment_status",
        # What the nightly retention jobs would delete, for each organization. Reads
        # rows and counts them; changes no data.
        "retention_report",
        "collectstatic",
        # First-account bootstrap and account recovery that self-hosted
        # installs tell an operator to run ("Forgot password" without email
        # names reset_password); each writes only the account it is given,
        # and AppConfig.ready stays mutation-free.
        "changepassword",
        "create_user",
        "createsuperuser",
        "reset_password",
        # Operator CLI for Omega product rollout grants and org/workspace
        # admission (audited, requires --actor / --by superuser).
        "omega_rollout",
        # Lists the staff accounts the admin code step would refuse, before
        # ADMIN_REQUIRE_2FA is turned on; reads users and writes nothing.
        "admin_staff_without_authenticator",
        # Counts gateway connectors in a PostgreSQL read-only transaction.
        "agentcc_check_catalog_refs",
        "omega_hub_maintainer",
        # Lists Hub publishers whose handle is reserved today; writes nothing.
        "omega_hub_reserved_handles",
        # Lists Hub versions with scripts or settings files that an upload may
        # not have today; reads the versions and their files, writes nothing.
        "omega_hub_other_scripts",
        "generate_swagger",
        "provision_sql_reader",
        "provision_sql_service",
        "grpcrunaioserver",
        "runserver",
        # Read the migration table and the migration files; write nothing.
        "showmigrations",
        "sqlmigrate",
        "rl_ready_roster",
        # RL billing lane preflight: reads settings and writes nothing.
        "rl_billing_preflight",
        "run_standalone_temporal_worker",
        "start_temporal_worker",
        # Dedicated single-slot worker for the opt-in Vapi recording backfill
        # queue; like start_temporal_worker it only polls Temporal.
        "start_vapi_backfill_worker",
    }
)

HOSTED_ENV_TYPES = frozenset({"prod", "production", "staging"})

# Application processes are never schema/bootstrap runners. A one-shot operator
# job may run one of these explicit management commands, but it does not enable
# mutation hooks during AppConfig initialization.
OPERATOR_STARTUP_MUTATION_COMMANDS = frozenset(
    {
        "migrate_simulate_credit_caps",
        "sync_billing_config",
        "expire_promotional_credits",
        "ch25_apply_schema",
        "ch25_remove_pg",
        "backfill_harness_agent_prompts",
        "backfill_legacy_scans",
        "backfill_score_tracer_project",
        # --apply drops or deletes ClickHouse trace partitions; the plan form
        # (bare or --check) is admitted by _ch_trace_retention_read_only.
        "ch_trace_retention",
        # Starts/steers the resumable Vapi recording backfill workflow.
        "backfill_vapi_minimal",
        # Seats every active member below Admin who is in no workspace, such as
        # those who made no request before an upgrade; only counts without --apply.
        "backfill_default_workspace_access",
        # Re-stamps the project of trace_session queue items left NULL when
        # ClickHouse was unreachable during 0117; safe to re-run.
        "rebackfill_queueitem_session_project",
        "ingest_alk_local_run",
        # Helm bootstrap Job: migrate, seeds, ClickHouse schema, CDC, schedules.
        "bootstrap_install",
        # Distributed SERVICE_TYPE=bootstrap: single-process Postgres bootstrap.
        "bootstrap_postgres",
        # Reconciles dataset columns/evals stuck in Running/Uploading states.
        "reconcile_stuck_columns",
        # Stages content-addressed archive fixtures for production certification.
        "certification_archive_fixture",
        # Admits a manual production certification campaign for an organization.
        "certification_campaign",
        # Stores a production certification credential set in the vault.
        "certification_credential_set",
        "createcachetable",
        # Explicit unreleased media cutover; command also requires the feature
        # disabled, quiescence acknowledgement and a fixed legacy cutoff.
        "cutover_attachment_media_sessions",
        "drop_legacy_observation_span",
        # Converts plaintext agent provider keys to ciphertext after a deploy.
        "encrypt_agent_api_keys",
        "encrypt_provider_credentials",
        # --fix repairs key metadata; the report form (without it) is admitted
        # by _agentcc_check_key_org_report_only.
        "agentcc_check_key_org",
        # Registers (--add) or revokes the public keys that sign the Console's
        # model calls; _console_run_signer_keys_read_only admits the list.
        "agentcc_console_run_signer_keys",
        # Encrypts gateway org-config secrets stored in clear (dry run without
        # --apply). No upgrade step runs it: see the command.
        "agentcc_encrypt_org_config_secrets",
        # Moves MCP secrets into the vault (--apply); the check, the dry run and
        # the count of kept values pass _mcp_migrate_secrets_read_only.
        "agentcc_mcp_migrate_secrets",
        # Sends the SIEM exports that are due; no schedule runs it.
        "agentcc_siem_deliver",
        # Drops a registered upstream OAuth client so the next sign-in registers a new one.
        "forget_upstream_client",
        # The monitor credential part of the post-rollout backfill, alone.
        "encrypt_monitor_webhooks",
        # Prepares the full history of Error Feed escalation for one workspace.
        "prepare_feed_escalation_evidence",
        "harness_versions_backfill",
        "integrations_reencrypt",
        "migrate",
        # Removes an old key from the metadata of simulation calls, once more after
        # the last process of the earlier release has ended.
        "scrub_call_metadata_keys",
        "seal_org_api_keys",
        "retire_organization_keys",
        # Reversible retirement is a dedicated bootstrap/operator action.
        "retire_org_keys_733",
        "retire_gateway_keys_733",
        "publish_retired_key_revocations",
        "hard_erase_member",
        "hard_erase_organization",
        "offboard_organization_member",
        "restart_demo_seeding",
        "replace_unedited_demo_rows",
        "seed_demo_workspace",
        "omega_hub_import_official",
        "omega_hub_ensure_official_publisher",
        "omega_hub_outbox",
        "omega_hub_retention",
        "omega_hub_rules_notify",
        "omega_hub_start_lines",
        "omega_hub_storage",
        # Delivers (or with --status reports) the Omega host-events outbox.
        "drain_omega_host_events",
        "sync_v2_security_entitlements",
        "provision_grouping_features",
        "enable_sampled_grouping",
        "requeue_budget_grouping",
        "requeue_failed_grouping",
        "requeue_investigations",
        "register_harness_release",
        "register_temporal_schedules",
        "reconcile_oss_upgrade_data",
        "seed_system_evals",
        # Pricing V2 / ee.cloud billing operator commands (hosted bootstrap/operator mode).
        "backfill_usage_summary",
        "create_stripe_products",
        # Bills new products beside a company's older plan; shows only, without --execute.
        "enable_custom_v2_dimensions",
        "generate_invoices",
        "grandfather_autoreload_consent",
        "ledger_legacy_backfill_repair",
        # Leaves our own companies out of the invoices; shows only, without --execute.
        "mark_internal_billing_exempt",
        # Move companies off the older plans. Without --execute they only list.
        "migrate_payg_to_team",
        "migrate_startup_program",
        # Tells Sales of contracts that end soon; shows only, without --execute.
        "notify_expiring_contracts",
        # Lists payments in the older wallet; books one by name, with --book and --yes.
        "older_wallet_payments",
        "provision_billing_v2_stripe",
        "reconcile_usage_from_event_log",
        # Puts usage events back that were set aside; shows only, without --execute.
        "requeue_set_aside_usage_events",
        # Ties month rows to their own Stripe invoice (shows only, without --apply).
        "retie_month_invoices",
        # Only a list: rights that stayed after the Security Pack was removed.
        "rights_without_security_pack",
        "run_contract_invoicing",
        "start_usage_consumer",
        "sync_v2_retention",
        "update_usage_entries",
        "seed_system_personas",
        "seed_ready_environments",
        "seed_rl_catalog",
        "purge_sql_results",
        "erase_metric_data",
        "topics_erase",
        # Recounts the Topics hours at once instead of on their schedule, and
        # checks them; resumable, a day of a lens per transaction.
        "backfill_topic_hour_counts",
        # Cloud receiver only: records one telemetry activation step.
        "telemetry_record_act_step",
        # Launch waitlist: deploy reconcile after migrate, and the operator switch.
        "waitlist",
        "waitlist_reconcile",
    }
)
# Developer tools that only the explicit local mode (./bin/dev manage) may run:
# makemigrations writes migration files into the checkout, and shell runs
# arbitrary code. Hosted processes and operator jobs never get them.
LOCAL_DEVELOPER_COMMANDS = frozenset({"makemigrations", "shell"})
OPERATOR_STARTUP_MUTATION_MODE = "operator"
OPERATOR_STARTUP_SERVICE_TYPE = "bootstrap"
OPERATOR_SHELL_ENV_VAR = "ALLOW_OPERATOR_SHELL"

# Temporal schedules are not database state, so every deploy may sync them
# without the operator's database authority. The registrar may run only the
# bare registration: no option can delete or narrow the schedule set, so a
# schedule this release does not define is never touched.
SCHEDULE_REGISTRAR_SERVICE_TYPE = "temporal-schedules"
SCHEDULE_REGISTRATION_COMMAND = "register_temporal_schedules"
SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE = "temporal-search-attributes"
SEARCH_ATTRIBUTE_REGISTRATION_COMMAND = "register_eval_task_search_attributes"


def startup_db_mutations_disabled() -> bool:
    """Return whether implicit AppConfig database mutations are disabled.

    Every Django initialization is mutation-free, including local development
    and processes whose deployment environment is absent or incomplete.
    Database bootstrap is an explicit one-shot management-command workflow,
    never a side effect of importing Django in a web, worker, shell, or
    diagnostic process.

    ``NO_STARTUP_DB_MUTATIONS`` remains a validated compatibility input, but a
    value of ``false`` can no longer re-enable the retired ``AppConfig.ready``
    mutation hooks. Explicit operator commands are authorized independently.
    """

    value = os.getenv("NO_STARTUP_DB_MUTATIONS")
    if value is not None and value not in {"true", "false"}:
        raise RuntimeError("NO_STARTUP_DB_MUTATIONS must be exactly 'true' or 'false'")
    return True


def hosted_startup_environment() -> bool:
    """Return whether this process belongs to a hosted deployment."""

    return (
        os.getenv("ENV_TYPE", "").strip().lower() in HOSTED_ENV_TYPES or is_cloud_env()
    )


def _management_command(argv: list[str]) -> str | None:
    """Extract a Django management command from a process argv."""

    if not argv:
        return None

    executable_path = os.path.normpath(argv[0]).replace("\\", "/")
    executable = os.path.basename(executable_path)
    path_parts = tuple(part for part in executable_path.split("/") if part)
    is_django_module_main = path_parts[-2:] == ("django", "__main__.py")
    if executable == "manage.py" and len(argv) >= 2:
        return argv[1]
    if executable in {"django-admin", "django-admin.py"} and len(argv) >= 2:
        return argv[1]
    if is_django_module_main and len(argv) >= 2:
        # CPython rewrites ``python -m django`` to django/__main__.py before
        # Django initializes the application registry.
        return argv[1]
    if (
        executable.startswith("python")
        and len(argv) >= 4
        and argv[1:3] == ["-m", "django"]
    ):
        return argv[3]
    return None


def operator_startup_mutation_authorized(argv: list[str]) -> bool:
    """Authorize one allowlisted command in a dedicated operator job.

    The two explicit environment values keep ordinary backend/worker pods and
    ad-hoc ``manage.py shell`` sessions out of the mutation path. The entrypoint
    also enforces this contract before executing any bootstrap command.
    """

    mode = os.getenv("STARTUP_DB_MUTATION_MODE", "disabled")
    if mode not in {"disabled", OPERATOR_STARTUP_MUTATION_MODE}:
        raise RuntimeError(
            "STARTUP_DB_MUTATION_MODE must be exactly 'disabled' or 'operator'"
        )
    return (
        mode == OPERATOR_STARTUP_MUTATION_MODE
        and os.getenv("SERVICE_TYPE") == OPERATOR_STARTUP_SERVICE_TYPE
        and _management_command(argv) in OPERATOR_STARTUP_MUTATION_COMMANDS
    )


def schedule_registration_authorized(argv: list[str]) -> bool:
    """Authorize the one-shot schedule registrar's closed command line."""

    command = _management_command(argv)
    return (
        os.getenv("SERVICE_TYPE") == SCHEDULE_REGISTRAR_SERVICE_TYPE
        and command == SCHEDULE_REGISTRATION_COMMAND
        and not argv[argv.index(command) + 1 :]
    )


def search_attribute_registration_authorized(argv: list[str]) -> bool:
    """Authorize only the dedicated registrar's bare registration command."""

    return (
        os.getenv("SERVICE_TYPE") == SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE
        and _management_command(argv) == SEARCH_ATTRIBUTE_REGISTRATION_COMMAND
        and not argv[argv.index(SEARCH_ATTRIBUTE_REGISTRATION_COMMAND) + 1 :]
    )


def operator_shell_authorized(argv: list[str]) -> bool:
    """Authorize an explicit self-hosted operator recovery ``manage.py shell``.

    Standalone installs default to ``ENV_TYPE=production``, which treats the
    process as hosted and denies ``LOCAL_DEVELOPER_COMMANDS``. Self-hosted
    operators still need a break-glass recovery shell without weakening
    ordinary pods, the bootstrap job, or Future AGI Cloud:

    - Never authorized on Future AGI Cloud (``is_cloud_env()``).
    - Only authorizes ``shell`` (never ``makemigrations`` or arbitrary commands).
    - Requires both ``NO_STARTUP_DB_MUTATIONS=false`` and
      ``ALLOW_OPERATOR_SHELL=true``.
    """
    if is_cloud_env():
        return False
    return (
        _management_command(argv) == "shell"
        and os.getenv("NO_STARTUP_DB_MUTATIONS") == "false"
        and os.getenv(OPERATOR_SHELL_ENV_VAR) == "true"
    )


def explicit_management_mutation_authorized(argv: list[str]) -> bool:
    """Authorize one allowlisted explicit command, never an AppConfig hook.

    Hosted deployments require the dedicated operator/bootstrap pair, except
    each Temporal registrar's bare registration. Local and self-hosted
    entrypoints preserve their documented migration workflow only when they
    explicitly export ``NO_STARTUP_DB_MUTATIONS=false``; that explicit local
    mode also runs the ``LOCAL_DEVELOPER_COMMANDS``. On self-hosted installs
    running under ``ENV_TYPE=production``, ``manage.py shell`` may additionally
    be opened for operator recovery with ``NO_STARTUP_DB_MUTATIONS=false`` and
    ``ALLOW_OPERATOR_SHELL=true`` (never on Cloud).
    """

    if os.getenv("SERVICE_TYPE") == SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE:
        return search_attribute_registration_authorized(argv)

    command = _management_command(argv)
    if command == "retire_org_keys_733":
        # Unlike developer commands, retirement never uses the local-mode bypass.
        return operator_startup_mutation_authorized(argv)
    explicit_local_mode = (
        os.getenv("NO_STARTUP_DB_MUTATIONS") == "false"
        and not hosted_startup_environment()
    )
    if command in LOCAL_DEVELOPER_COMMANDS:
        if command == "shell" and operator_shell_authorized(argv):
            return True
        return explicit_local_mode
    if command not in OPERATOR_STARTUP_MUTATION_COMMANDS:
        return False
    if operator_startup_mutation_authorized(argv) or schedule_registration_authorized(
        argv
    ):
        return True
    return explicit_local_mode


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _agentcc_check_key_org_report_only(options: list[str]) -> bool:
    """The read-only report: bare or ``--org <uuid>``, never ``--fix``."""
    return not options or (
        len(options) == 2 and options[0] == "--org" and _is_uuid(options[1])
    )


def _console_run_signer_keys_read_only(options: list[str]) -> bool:
    """Permit listing the keys (no option) and the help text.

    Closed forms only: ``--add``, ``--revoke``, their argparse abbreviations and
    unknown future flags stay blocked unless authorized as an operator mutation.
    """
    return options in ([], ["-h"], ["--help"])


def _seal_org_api_keys_read_only(options: list[str]) -> bool:
    """Permit read-only ``seal_org_api_keys --status`` / ``--dry-run`` / ``--check`` inspections."""
    read_only_flags = {"--status", "--dry-run", "--check"}
    if not any(tok in read_only_flags for tok in options):
        return False
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in read_only_flags:
            index += 1
        elif (
            token in {"--database", "--batch-size"}
            and following
            and not following.startswith("-")
        ):
            index += 2
        else:
            return False
    return True


def _harness_backfill_check_only(options: list[str]) -> bool:
    """The read-only ``harness_versions_backfill --check`` form, and nothing else.

    Only exact tokens pass: ``--check``, ``--json``, ``--job <uuid>`` and
    ``--output <path>`` (a local file, not the database). Abbreviations and ``=`` forms
    stay blocked.
    """
    if "--check" not in options:
        return False
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in {"--check", "--json"}:
            index += 1
        elif token == "--job" and _is_uuid(following):
            index += 2
        elif token == "--output" and following and not following.startswith("-"):
            index += 2
        else:
            return False
    return True


def _mcp_migrate_secrets_read_only(options: list[str]) -> bool:
    """Permit ``agentcc_mcp_migrate_secrets`` without ``--apply``.

    The dry run (no flag), ``--check`` and the count of ``--remove-kept`` write
    nothing. Only exact tokens pass, so argparse abbreviations (such as ``--ap``
    for ``--apply``) and unknown flags stay blocked unless authorized as an
    operator mutation.
    """
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in {"-h", "--help", "--check", "--remove-kept"}:
            index += 1
        elif token == "--org" and _is_uuid(following):
            index += 2
        elif (
            token == "--servers-before" and following and not following.startswith("-")
        ):
            index += 2
        else:
            return False
    return True


def _ledger_legacy_backfill_repair_read_only(options: list[str]) -> bool:
    """Permit read-only ``ledger_legacy_backfill_repair`` dry runs (no ``--apply``).

    Only exact non-mutating options pass so argparse abbreviations (such as
    ``--ap`` for ``--apply``) and unknown future flags stay blocked unless
    explicitly authorized as an operator mutation.
    """
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in {"-h", "--help", "--json", "--fail-on-skipped"}:
            index += 1
        elif token == "--phase" and following in {
            "all",
            "buckets",
            "payment-intents",
        }:
            index += 2
        elif token in {"--org-id", "--cursor"} and _is_uuid(following):
            index += 2
        elif (
            token
            in {
                "--batch-size",
                "--limit",
                "--lock-timeout-ms",
                "--statement-timeout-ms",
            }
            and following.isdigit()
        ):
            index += 2
        elif token == "--database" and following and not following.startswith("-"):
            index += 2
        else:
            return False
    return True


def _ch_trace_retention_read_only(options: list[str]) -> bool:
    """Permit the ``ch_trace_retention`` plan (bare or ``--check``), never ``--apply``.

    The plan only reads ClickHouse ``system.parts`` and the trace tables (plus
    Postgres in policy mode). Only exact tokens pass, so argparse abbreviations
    (such as ``--ap`` for ``--apply``), ``=`` forms and unknown flags stay
    blocked unless authorized as an operator mutation.
    """
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in {"-h", "--help", "--check", "--oldest-first"}:
            index += 1
        elif token == "--org" and _is_uuid(following):
            index += 2
        elif token in {"--partition", "--max-gb"} and following.isdigit():
            index += 2
        elif (
            token in {"--table", "--cluster"}
            and following
            and not following.startswith("-")
        ):
            index += 2
        else:
            return False
    return True


def _reconcile_stuck_columns_read_only(options: list[str]) -> bool:
    """True only when ``reconcile_stuck_columns`` runs without ``--apply``."""
    index = 0
    while index < len(options):
        token = options[index]
        following = options[index + 1] if index + 1 < len(options) else ""
        if token in {"-h", "--help", "--dry-run", "--skip-evals"}:
            index += 1
        elif token == "--batch-size" and following.isdigit():
            index += 2
        elif token == "--dataset-id" and _is_uuid(following):
            index += 2
        else:
            return False
    return True


def guarded_management_command(argv: list[str]) -> str | None:
    """Return a Django command forbidden during mutation-free startup."""

    command = _management_command(argv)
    # This one-shot has no other duties, including normally safe commands.
    if os.getenv("SERVICE_TYPE") == SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE:
        return command
    if command is None or command in STARTUP_SAFE_MANAGEMENT_COMMANDS:
        return None
    if command == "agentcc_check_key_org" and _agentcc_check_key_org_report_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if (
        command == "agentcc_console_run_signer_keys"
        and _console_run_signer_keys_read_only(argv[argv.index(command) + 1 :])
    ):
        return None
    if command == "seal_org_api_keys" and _seal_org_api_keys_read_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if command == "harness_versions_backfill" and _harness_backfill_check_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if (
        command == "ledger_legacy_backfill_repair"
        and _ledger_legacy_backfill_repair_read_only(argv[argv.index(command) + 1 :])
    ):
        return None
    if command == "ch_trace_retention" and _ch_trace_retention_read_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if command == "agentcc_mcp_migrate_secrets" and _mcp_migrate_secrets_read_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if command == "prepare_feed_escalation_evidence" and argv[
        argv.index(command) + 1 :
    ] in (["-h"], ["--help"]):
        return None
    if command == "retire_org_keys_733":
        retire_options = set(argv[argv.index(command) + 1 :])
        if "--dry-run" in retire_options and retire_options <= {
            "--dry-run",
            "--reverse",
        }:
            return None
    if command == "replace_unedited_demo_rows":
        # The bare dry run prints counts only: it locks no row and writes nothing.
        if argv[argv.index(command) + 1 :] == ["--dry-run"]:
            return None
    if command == "reconcile_stuck_columns" and _reconcile_stuck_columns_read_only(
        argv[argv.index(command) + 1 :]
    ):
        return None
    if command == "migrate":
        # Django 5.1 runs --prune before the --check exit. Permit only this
        # closed check-only form, not arbitrary options containing --check.
        options = argv[argv.index(command) + 1 :]
        if "--check" in options and set(options) <= {
            "--check",
            "--noinput",
            "--no-input",
        }:
            return None
    if command == "makemigrations":
        # The review check: it reports missing or conflicting migrations and
        # writes no file. Only this closed form, as for migrate --check.
        options = set(argv[argv.index(command) + 1 :])
        required = {"--check", "--dry-run"}
        if required <= options <= required | {"--noinput", "--no-input"}:
            return None
    return command


def _seed_prompt_labels_after_migrate(sender, **kwargs):
    """Auto-seed global default prompt labels and starter prompt templates
    after every migrate.

    Fresh databases had neither the Production/Staging/Development system
    labels (TH-7261) nor starter sample PromptBaseTemplate rows for the
    "Start with a template" library. Both seeds are idempotent and run only
    under the authorized migrate hook, keeping application startup
    mutation-free.
    """
    try:
        from model_hub.models.prompt_label import PromptLabel

        created = PromptLabel.create_default_system_labels()
        if created:
            logger.info(
                "default_prompt_labels_seeded",
                created=[label.name for label in created],
            )
    except Exception:
        logger.exception("default_prompt_label_seed_failed")

    try:
        from model_hub.models.prompt_base_template import PromptBaseTemplate

        created_templates = PromptBaseTemplate.create_default_sample_templates()
        if created_templates:
            logger.info(
                "default_prompt_base_templates_seeded",
                created=[template.name for template in created_templates],
            )
    except Exception:
        logger.exception("default_prompt_base_template_seed_failed")

    try:
        from tfc.management.commands.reconcile_oss_upgrade_data import reconcile_all

        using = kwargs.get("using") or "default"
        summary = reconcile_all(using=using)
        logger.info("oss_upgrade_data_reconciled", summary=summary)
    except Exception:
        logger.exception("oss_upgrade_data_reconcile_failed")
        if sender is not None:
            raise


class ModelHubConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "model_hub"

    def ready(self):
        # Import signal handlers, then enforce the mutation-free startup
        # contract before any application process can serve work.
        # Never mutate a database while the application registry initializes.
        import sys

        import model_hub.signals  # noqa: F401

        startup_db_mutations_disabled()
        if command := guarded_management_command(sys.argv):
            if not explicit_management_mutation_authorized(sys.argv):
                if command == SEARCH_ATTRIBUTE_REGISTRATION_COMMAND:
                    raise RuntimeError(
                        f"{command} is disabled during mutation-free startup. "
                        f"Run the one-shot SERVICE_TYPE={SEARCH_ATTRIBUTE_REGISTRAR_SERVICE_TYPE} "
                        "service without command-line options."
                    )
                raise RuntimeError(
                    f"{command} is disabled during mutation-free startup. "
                    f"Only {sorted(OPERATOR_STARTUP_MUTATION_COMMANDS)} may run "
                    "in a one-shot SERVICE_TYPE=bootstrap process with "
                    "STARTUP_DB_MUTATION_MODE=operator, or via the explicit "
                    "local migration mode (NO_STARTUP_DB_MUTATIONS=false outside "
                    "a hosted deployment, as ./bin/dev manage runs), which also "
                    f"allows {sorted(LOCAL_DEVELOPER_COMMANDS)}. "
                    "For operator account and rollout tasks without a shell, "
                    "use `manage.py create_user --staff --superuser` and "
                    "`manage.py omega_rollout`. "
                    "For break-glass self-hosted operator recovery (never allowed on Cloud), "
                    "run `manage.py shell` with NO_STARTUP_DB_MUTATIONS=false and "
                    "ALLOW_OPERATOR_SHELL=true."
                )
            if command == "migrate":
                post_migrate.connect(
                    _seed_prompt_labels_after_migrate,
                    sender=self,
                    dispatch_uid="model_hub_seed_default_prompt_labels",
                )
        logger.info("Mutation-free startup; no implicit seed or schema setup")
        from evaluations.engine.version_switch import log_eval_version_switch_state
        from model_hub.utils.bedrock_auth_guard import (
            install_bedrock_bearer_auth_guard,
        )

        log_eval_version_switch_state()
        install_bedrock_bearer_auth_guard()


##################################################
##################################################
##################################################

# types of model input
# numerical data: continuous , Discrete Data
# Categorical Data
# Text Data
# Natural Language: Human language text (e.g., articles, social media posts).
# Structured Text: Data that comes in a structured format like JSON or XML.
# Unstructured Text: Free-form text without any specific forma
# Image Data
# Audio Data
# Video Data
# Time-Series Data:
# Sequential Data: Data points indexed in time order (e.g., stock prices, weather data).
# Event Log Data: Timestamped logs of events (e.g., web logs, transaction logs).
# Geospatial Data:
# Coordinate Data: Latitude and longitude points.
# Map Data: Data used in mapping and geographical information systems (GIS).
# Sensor Data:

# IoT Data: Data from Internet of Things devices.
# Biometric Data: Fingerprints, facial recognition data.
# Graph Data:

# Networks: Data representing nodes and connections (e.g., social networks, neural networks).
# Trees: Hierarchical data structures.
# Complex Data Structures:

# Hierarchical Data: Data in tree-like structures.
# Mixed Data Types: Combinations of different types (e.g., a dataset with images, text, and numerical values).
# Synthetic / Artificial Data:

# Generated Data: Data generated through simulations or algorithms to model real-world phenomena.
# Encoded Data:

# One-Hot Encoding: Representing categorical data as binary vectors.
# Feature Vectors: Numerically encoded features of complex data (e.g., text, images).
# Sequence Data:

# DNA Sequences: Genetic data.
# Instruction Sequences: Step-by-step instructions or commands.

##################################################
##################################################
##################################################

# supported ai tasks

# text to speech
# ner
# classification
# regression
# image all
# lllm all
