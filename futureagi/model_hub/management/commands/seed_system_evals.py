"""
Management command: seed_system_evals

Loads system eval templates from YAML files and upserts them into the database.
Idempotent — safe to run multiple times, in dev, staging, or prod.

Usage:
    python manage.py seed_system_evals              # Normal run
    python manage.py seed_system_evals --dry-run    # Preview changes
    python manage.py seed_system_evals --force      # Re-apply all, ignore version cache
    python manage.py seed_system_evals --verbose     # Log each eval processed

YAML files are in: model_hub/system_evals/{function,agent,specialty}/*.yaml
"""

from pathlib import Path

import structlog
import yaml
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

logger = structlog.get_logger(__name__)

# Bump this when system evals change. Seeder skips if DB is already at this version.
# 19: dev's voice-agent evals (18) plus this branch's MODEL_SERVING_URL-aware
# embedding evals (17), so a database seeded at either one re-seeds.
# 21: conversation-evidence criteria for task, field intake, queries, and hallucination.
# 23: word_info_preserved counts hits from the alignment, so insertions lower the score.
# 24: ndcg_at_k no longer counts duplicate retrievals, so it stays within 1.0.
# 25: matthews_correlation computes multiclass MCC instead of rescaled accuracy.
# 26: the 24 ndcg_at_k fix landed after 25, so it ships as 26.
# 29: contains_any / contains_none ignore blank keywords and regex_pii_detection
# rejects unsupported detect_types instead of silently narrowing the scan.
# 30: spearman_correlation uses Pearson over midranks and scores constant input as undefined.
# After 30: link checks ignore prose and require operator-approved public
# destinations. They need any version above 30; the number is set only here.
# 32: refresh stored answer_similarity and jaro_winkler_similarity transposition math.
# 33: mean_average_precision credits each relevant document once, so duplicate
# retrievals no longer push AP past 1.0.
# 34: retrieval evals normalize scalar references and hypotheses as single items.
# 37: install citation_quality on existing catalogs.
# 38: link checks validate URL format only, without DNS or network requests
# (shipped on main as version 33 in v1.59.0; renumbered above dev's 37 so
# installs at 33, 34 or 37 re-seed and pick up every change).
# 39: BLEU and CodeBLEU score short answers over the available n-gram orders.
# 40: restore add-one smoothing for answers of four or more tokens.
# 41: CodeBLEU scores on BLEU alone when the reference has no code keywords;
#     GLEU pools n-gram matches across orders instead of a geometric mean.
# 42: mean_average_precision takes an optional k (AP@k); non_llm_context_precision
#     takes an optional noise_score with response/reference_answer inputs.
# 43: is_refusal matches whole refusal phrases and normalizes curly quotes.
# 44: add secret_key_detection and prompt_injection_detection to the catalogue.
# 46: payment_agent_policy / payment_policy_adherence (231, 232); base was
#     already at 45, so bump past it to seed the new evals.
# 47: refresh the stored numeric_similarity number parser (base was already at 45).
# 48: regex_pii_detection no longer accepts "|" in an email TLD and skips SSNs
#     with an all-zero group (000, 00, 0000) or the never-issued 666 area.
#     (base was already at 45.)
# 49: latency_check, audio_signal_metrics, fleiss_kappa, and code_complexity
#     raise ValueError on unparseable inputs so the runner reports Error.
# 50: detect_hallucination treats both context and input as grounding sources
#     so outputs faithfully reflecting an inaccurate input premise are not flagged.
# 51: tone gets an explicit choice_scores mapping, so installs seeded earlier
#     re-seed it instead of keeping the empty mapping.
# 52: WER/CER/MER/WIL/WIP support optional normalize and tokenize (auto/word/char)
#     params for punctuation/full-width normalization and CJK-aware tokenization.
# 53: add five simulation-level CustomCodeEval templates (290-293, 295).
# 54: detect_hallucination marks input optional for outbound calls.
# 55: add eleven pure-Python voice math CustomCodeEval templates (248-267).
# 56: add eight pure-Python CUA math CustomCodeEval templates (268-279).
# 57: add eight misc CustomCodeEval templates (236, 239, 297-299, 304, 365, 367).
# 58: add seven pure-Python code-specialist CustomCodeEval templates (283-289).
# 59: add four hybrid voice CustomCodeEval templates (253-256).
# 60: add trace-backed tool_call_loop_repetition evaluator (220).
# 61: latency_check, fleiss_kappa and code_complexity score 0 again when the
#     graded text cannot be parsed: an error stops an SDK batch and drops the
#     row from an average. Only audio_signal_metrics still raises (its settings).
#     tone matches v1.68.0 without choice_scores.
# 62: list the 43 CUA, simulation, voice, code-specialist and misc code evals
#     that were hidden, and add 17 judges: reasoning (368-372), healthcare
#     (373-376), finance (377-380) and sales (381-384).
# 63: answer_similarity's PhoneticSimilarity comparator uses standard Soundex
#     (vowels separate repeated codes: Tymczak -> T522, Honeyman -> H555).
# 64: count repeated actions in order-independent trajectory_match scores.
# 65: read uploaded and inline images; report unreadable images as errors.
# 66: return errors when audio, METEOR or an external API cannot run.
# 67: require the search terms, pattern and bounds for five text checks.
# 68: average relevance over every document in eval_ranking.
# 69: validate legacy text settings at execution, including forbidden keywords.
# 70: read image properties from the header without requiring pixel data.
# 71: keep API client rejections distinct from unavailable evaluators.
SYSTEM_EVALS_VERSION = 71
# Postgres advisory-lock key. Serialises concurrent seed_evals() calls
# across pods so the bulk_create path can't race on new eval_ids. Any
# stable 64-bit constant works; this one is arbitrary.
_SEED_EVALS_LOCK_KEY = 0x5EED_E7A1

SYSTEM_EVALS_DIR = Path(__file__).resolve().parent.parent.parent / "system_evals"

# The libyaml parser builds the same safe types as yaml.safe_load, much faster.
# PyYAML leaves it out when it was built without libyaml.
_YAML_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_yaml_evals():
    """Load all YAML eval definitions from the system_evals directory."""
    evals = []
    for subdir in ("function", "agent", "specialty"):
        dirpath = SYSTEM_EVALS_DIR / subdir
        if not dirpath.exists():
            continue
        for filepath in sorted(dirpath.glob("*.yaml")):
            try:
                with open(filepath) as f:
                    data = yaml.load(f, Loader=_YAML_SAFE_LOADER)
                if data:
                    data["_source_file"] = str(filepath.relative_to(SYSTEM_EVALS_DIR))
                    data["_track"] = subdir
                    evals.append(data)
            except Exception as e:
                logger.error("yaml_load_error", file=str(filepath), error=str(e))
    return evals


def seed_evals(dry_run=False, force=False, verbose=False):
    """
    Core seeding logic. Called by the management command and by apps.py on startup.

    Wrapped in a transaction-scoped advisory lock so concurrent pod startups
    can't race on bulk_create for newly-added eval_ids (TH-5501).

    Returns (created, updated, skipped) counts.
    """
    from django.core.cache import cache
    from django.db import connection

    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.services.eval_tasks.reconciler import (
        carry_revisions_over_template_refresh,
    )

    with transaction.atomic():
        # Serialise concurrent seeders. pg_advisory_xact_lock releases at
        # COMMIT/ROLLBACK, so a killed pod can't leave an orphan lock.
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", [_SEED_EVALS_LOCK_KEY])

        yaml_evals = load_yaml_evals()
        if not yaml_evals:
            logger.warning("no_yaml_evals_found", dir=str(SYSTEM_EVALS_DIR))
            return 0, 0, 0

        eval_ids = {e["eval_id"] for e in yaml_evals}
        templates = EvalTemplate.no_workspace_objects.using(connection.alias)
        system_templates = templates.filter(
            eval_id__in=eval_ids,
            owner=OwnerChoices.SYSTEM.value,
            organization__isnull=True,
            workspace__isnull=True,
        )

        # The cache can outlive a database restore. Check IDs on the locked
        # database before skipping; a partial restore can also contain old configs.
        cached_version = 0 if force else cache.get("system_evals_version", 0)
        if cached_version >= SYSTEM_EVALS_VERSION:
            existing_ids = set(system_templates.values_list("eval_id", flat=True))
            if existing_ids == eval_ids:
                if verbose:
                    logger.info("system_evals_up_to_date", version=SYSTEM_EVALS_VERSION)
                return 0, 0, 0
            if cached_version > SYSTEM_EVALS_VERSION:
                raise CommandError(
                    f"System eval templates are missing at version {cached_version}. "
                    f"Run the matching seeder (local version: {SYSTEM_EVALS_VERSION})."
                )

        existing_by_eval_id = {t.eval_id: t for t in system_templates}

        created_count = 0
        updated_count = 0
        skipped_count = 0

        to_create = []
        to_update = []

        for eval_def in yaml_evals:
            eval_id = eval_def["eval_id"]
            name = eval_def["name"]

            # Build the template fields from YAML
            fields = _yaml_to_template_fields(eval_def)

            if eval_id in existing_by_eval_id:
                # Update existing
                existing = existing_by_eval_id[eval_id]
                changed = False
                for field_name, value in fields.items():
                    if getattr(existing, field_name, None) != value:
                        setattr(existing, field_name, value)
                        changed = True

                if changed:
                    to_update.append(existing)
                    updated_count += 1
                    if verbose:
                        logger.info("eval_updated", name=name, eval_id=eval_id)
                else:
                    skipped_count += 1
                    if verbose:
                        logger.info("eval_unchanged", name=name, eval_id=eval_id)
            else:
                # Create new
                to_create.append(EvalTemplate(**fields))
                created_count += 1
                if verbose:
                    logger.info("eval_created", name=name, eval_id=eval_id)

        if dry_run:
            logger.info(
                "dry_run_summary",
                would_create=created_count,
                would_update=updated_count,
                unchanged=skipped_count,
            )
            return created_count, updated_count, skipped_count

        if to_create:
            templates.bulk_create(to_create, ignore_conflicts=True)
        if to_update:
            update_fields = [
                "name",
                "description",
                "criteria",
                "eval_tags",
                "config",
                "choices",
                "multi_choice",
                "owner",
                "eval_type",
                "visible_ui",
                "output_type_normalized",
                "pass_threshold",
                "choice_scores",
                "allow_edit",
                "allow_copy",
                "updated_at",
            ]
            # An upgrade is not a user edit: continuous eval tasks keep their
            # results instead of re-running, and re-billing, their history.
            with carry_revisions_over_template_refresh([t.pk for t in to_update]):
                system_templates.bulk_update(to_update, update_fields)

        # Update version cache
        try:
            cache.set("system_evals_version", SYSTEM_EVALS_VERSION, timeout=None)
        except Exception:
            pass  # Cache unavailable — seeder still works, just re-runs next time

    logger.info(
        "system_evals_seeded",
        created=created_count,
        updated=updated_count,
        unchanged=skipped_count,
        total=len(yaml_evals),
        version=SYSTEM_EVALS_VERSION,
    )

    return created_count, updated_count, skipped_count


def _eval_accepts_pdf(config):
    """True when any of the eval's params accepts a PDF input. The picker
    filters on eval_tags, so this is what fills the PDF filter chip."""
    param_modalities = (config or {}).get("param_modalities") or {}
    for modalities in param_modalities.values():
        if isinstance(modalities, (list, tuple)) and any(
            str(m).upper() == "PDF" for m in modalities
        ):
            return True
    return False


def _yaml_to_template_fields(eval_def):
    """Convert a YAML eval definition dict into EvalTemplate field values."""
    from model_hub.models.choices import OwnerChoices
    from tfc.ee_gating import is_oss

    track = eval_def.get("_track", "agent")
    # In OSS, agent evals run as LLM-as-a-Judge (CustomPromptEvaluator)
    # since AgentEvaluator requires the ee module.
    if is_oss():
        eval_type_map = {"function": "code", "agent": "llm", "specialty": "llm"}
    else:
        eval_type_map = {"function": "code", "agent": "agent", "specialty": "agent"}

    # Build config dict
    config = eval_def.get("config", {})

    # For function evals, ensure code is in config
    if track == "function" and "code" in eval_def:
        config["code"] = eval_def["code"]
        config["eval_type_id"] = "CustomCodeEval"

    # For agent evals, ensure rule_prompt is in config
    if track in ("agent", "specialty"):
        if "rule_prompt" not in config and eval_def.get("criteria"):
            config["rule_prompt"] = eval_def["criteria"]
        if is_oss():
            config["eval_type_id"] = "CustomPromptEvaluator"
        else:
            config.setdefault("eval_type_id", "AgentEvaluator")

    if eval_def.get("display_name"):
        config["display_name"] = eval_def["display_name"]

    # Permissions
    permissions = eval_def.get("permissions", {})
    allow_edit = permissions.get("allow_edit", False)  # System evals default to no edit
    allow_copy = permissions.get("allow_copy", True)  # But copy is allowed

    eval_tags = list(eval_def.get("eval_tags", []) or [])
    if _eval_accepts_pdf(config) and "PDF" not in eval_tags:
        eval_tags.append("PDF")

    # Output type mapping
    output = config.get("output", "Pass/Fail")
    output_type_normalized = eval_def.get("output_type_normalized")
    if not output_type_normalized:
        if output == "Pass/Fail":
            output_type_normalized = "pass_fail"
        elif output in ("score", "numeric"):
            output_type_normalized = "percentage"
        elif output == "choices":
            output_type_normalized = "deterministic"
        else:
            output_type_normalized = "percentage"

    return {
        "eval_id": eval_def["eval_id"],
        "name": eval_def["name"],
        "description": eval_def.get("description", ""),
        "criteria": eval_def.get("criteria", ""),
        "eval_tags": eval_tags,
        "config": config,
        "choices": eval_def.get("choices"),
        "multi_choice": eval_def.get("multi_choice", False),
        "owner": OwnerChoices.SYSTEM.value,
        "organization": None,
        "workspace": None,
        "eval_type": eval_type_map.get(track, "agent"),
        "visible_ui": eval_def.get("visible_ui", True),
        "output_type_normalized": output_type_normalized,
        "pass_threshold": eval_def.get("pass_threshold", 0.5),
        "choice_scores": eval_def.get("choice_scores"),
        "allow_edit": allow_edit,
        "allow_copy": allow_copy,
    }


class Command(BaseCommand):
    help = "Seed system eval templates from YAML config files."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview changes without writing to the database.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-apply all templates, ignoring version cache.",
        )
        parser.add_argument(
            "--verbose",
            action="store_true",
            help="Log each eval being processed.",
        )

    def handle(self, *args, **options):
        created, updated, skipped = seed_evals(
            dry_run=options["dry_run"],
            force=options["force"],
            verbose=options["verbose"],
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"System evals: {created} created, {updated} updated, {skipped} unchanged."
            )
        )
