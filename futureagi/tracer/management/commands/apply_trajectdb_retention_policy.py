"""Apply TrajectDB's native Hot/Warm/Cold/Tape/Expire policy."""

from __future__ import annotations

import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.services.trajectdb.tiering import (
    DEFAULT_COLD_DAYS,
    DEFAULT_EXPIRE_DAYS,
    DEFAULT_TAPE_DAYS,
    DEFAULT_WARM_DAYS,
    TieringError,
    apply_retention_policy,
)


def _days(name: str, default: int) -> int:
    value = os.environ.get(name, "")
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise CommandError(f"{name} must be an integer") from exc


def _boolean(name: str, default: bool) -> bool:
    value = os.environ.get(name, "")
    if not value:
        return default
    if value.strip().lower() in {"1", "true", "yes", "on"}:
        return True
    if value.strip().lower() in {"0", "false", "no", "off"}:
        return False
    raise CommandError(f"{name} must be a boolean")


class Command(BaseCommand):
    help = "Apply TrajectDB's Hot to Warm to Cold to Tape to Expire retention policy."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--warm-days", type=int, default=None)
        parser.add_argument("--cold-days", type=int, default=None)
        parser.add_argument("--tape-days", type=int, default=None)
        parser.add_argument("--expire-days", type=int, default=None)
        parser.add_argument(
            "--keep-eval-scores-forever",
            action=__import__("argparse").BooleanOptionalAction,
            default=None,
        )

    def handle(self, *args, **options):
        try:
            config = settings.TRAJECTDB
            result = apply_retention_policy(
                warm_days=(
                    options["warm_days"]
                    if options["warm_days"] is not None
                    else _days("TRAJECTDB_TIER_WARM_DAYS", DEFAULT_WARM_DAYS)
                ),
                cold_days=(
                    options["cold_days"]
                    if options["cold_days"] is not None
                    else _days("TRAJECTDB_TIER_COLD_DAYS", DEFAULT_COLD_DAYS)
                ),
                tape_days=(
                    options["tape_days"]
                    if options["tape_days"] is not None
                    else _days("TRAJECTDB_TIER_TAPE_DAYS", DEFAULT_TAPE_DAYS)
                ),
                expire_days=(
                    options["expire_days"]
                    if options["expire_days"] is not None
                    else _days("TRAJECTDB_TIER_EXPIRE_DAYS", DEFAULT_EXPIRE_DAYS)
                ),
                keep_eval_scores_forever=(
                    options["keep_eval_scores_forever"]
                    if options["keep_eval_scores_forever"] is not None
                    else _boolean("TRAJECTDB_KEEP_EVAL_SCORES_FOREVER", True)
                ),
                url=config.get("TRAJECTDB_URL"),
                api_key=(
                    config.get("TRAJECTDB_ADMIN_API_KEY")
                    or config.get("TRAJECTDB_API_KEY")
                ),
                api_key_file=(
                    config.get("TRAJECTDB_ADMIN_API_KEY_FILE")
                    or config.get("TRAJECTDB_API_KEY_FILE")
                ),
                ca_cert=config.get("TRAJECTDB_CA_CERT"),
                dry_run=options["dry_run"],
            )
        except (TieringError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, sort_keys=True))
