"""Creation-time native identity; callers pass an authorized live Dataset.

HTTP callers must resolve it with scoped_dataset_queryset and require workspace
write permission. Worker callers use the admitted dataset, never tenant JSON.
No helper here is called by GET or infers historical example correspondence.
"""

from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

from django.db import transaction

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    canonical_content_hash,
    create_dataset_version,
)
from model_hub.services.eval_version_definition import definition_sha256
from model_hub.services.experiment_defaults import declared_higher_is_better
from model_hub.services.experiment_run_creation import (
    _task_snapshot,
    create_experiment_run,
)
from model_hub.services.experiment_run_writes import (
    RunWriteError,
    _digest,
    _planned,
    _uuid,
    verified_prompt_evidence,
)
from model_hub.services.experiment_spend_cap import SPEND_CAP_LIMIT_KEY
from model_hub.services.recorded_evaluators import (
    DEFINITION,
    DEFINITION_SOURCE,
    is_definition,
    pins_definition,
    recorded_definition,
    recorded_version,
)
from model_hub.services.trial_reducers import reducer_refusal
from tfc.routers import force_primary


@dataclass(frozen=True)
class SnapshotIdentity:
    source_row_id: UUID
    snapshot_row_id: UUID
    example_id: UUID
    version_item_id: UUID

    def to_json(self):
        return {key: str(value) for key, value in vars(self).items()}


def live_dataset(dataset, *, lock=False):
    """Revalidate, but never widen, the dataset already authorized by the caller."""
    qs = Dataset.no_workspace_objects.select_related("organization", "workspace")
    if lock:
        qs = qs.select_for_update(of=("self",))
    live = qs.filter(
        id=dataset.pk,
        organization_id=dataset.organization_id,
        workspace_id=dataset.workspace_id,
        deleted=False,
    ).first()
    if live is None:
        raise RunWriteError("dataset was not found in the authorized scope")
    return live


def native_workspace(dataset, workspace_id=None, *, actor=None):
    """Validate scope separately; never relabel a legacy dataset/version tenant."""
    from accounts.models.user import User
    from accounts.models.workspace import Workspace

    workspace_id = workspace_id if workspace_id is not None else dataset.workspace_id
    if workspace_id is None:
        return None
    scope = Workspace.no_workspace_objects.filter(
        pk=_uuid(workspace_id),
        organization_id=dataset.organization_id,
        deleted=False,
        is_active=True,
    ).first()
    if (
        scope is None
        or (dataset.workspace_id and scope.pk != dataset.workspace_id)
        or (dataset.workspace_id is None and not scope.is_default)
    ):
        raise RunWriteError("workspace is not an authorized native dataset scope")
    if actor is not None:
        actor = User.objects.filter(pk=actor.pk, is_active=True).first()
        if (
            actor is None
            or not actor.can_access_organization(dataset.organization)
            or not actor.can_write_to_workspace(scope)
        ):
            raise RunWriteError(
                "actor cannot write to the native authorization workspace"
            )
    return scope


def native_prompt_config(native):
    """Private provider inputs resolved identically at admission and dispatch."""
    from model_hub.services.experiment_config_resolver import resolve_prompt_config

    try:
        resolved = resolve_prompt_config(native)
    except ValueError as exc:
        raise RunWriteError("native prompt configuration is unavailable") from exc
    return {
        key: value
        for key, value in resolved.items()
        if key not in {"name", "model_display_name"}
    }


def native_config_hash(native, *, prompt, resolved=None):
    """The one definition of a variant's configuration identity.

    Used when a run is bound and when an earlier run is matched for carry-over.
    """
    if prompt:
        if resolved is None:
            resolved = native_prompt_config(native)
        return _digest(
            {"prompt_version_id": str(native.prompt_version_id), "effective": resolved}
        )
    return _digest(
        {
            "graph_id": str(native.graph_id),
            "version_id": str(native.graph_version_id),
        }
    )


def carried_snapshot_row_ids(run):
    """Snapshot rows whose earlier results were copied into this run, not run."""
    identity = (run.metadata or {}).get("native_identity", {})
    value = (
        identity.get("carried_snapshot_row_ids") if isinstance(identity, dict) else None
    )
    return {str(row) for row in value} if isinstance(value, list) else set()


def snapshot_examples(snapshot):
    """Validate the complete map, including deleted/mixed version references."""
    links = list(
        snapshot.examples.select_related("version_item", "snapshot_row").order_by(
            "row_order", "id"
        )
    )
    if not links or len(links) > 10000:
        raise RunWriteError("native snapshot must contain 1 to 10000 examples")
    for link in links:
        if (
            link.version_item.deleted
            or link.snapshot_row.deleted
            or link.version_item.dataset_version_id != snapshot.dataset_version_id
            or link.snapshot_row.dataset_id != snapshot.snapshot_dataset_id
        ):
            raise RunWriteError("native example binding is unavailable or inconsistent")
    if len({link.version_item.example_id for link in links}) != len(links):
        raise RunWriteError("native snapshot has ambiguous example identities")
    return links


@dataclass(frozen=True)
class BoundExample:
    source_row_id: UUID
    snapshot_row: Row
    version_item: DatasetVersionItem
    row_order: int

    @property
    def snapshot_row_id(self) -> UUID:
        return self.snapshot_row.pk

    @property
    def version_item_id(self) -> UUID:
        return self.version_item.pk


def http_version_examples(binding, run) -> list[BoundExample]:
    """Resolve a sealed selected map; never consult live source rows or pointers.

    Each http_examples entry pins four UUIDs, content_hash and row_order.
    This membership check does not replace evaluator/dispatch authorization.
    """
    identity = (run.metadata or {}).get("native_identity", {})
    snapshot, version = binding.snapshot, run.dataset_version
    if run.experiment_id is None:
        raise RunWriteError("HTTP example map requires a bound experiment")
    dataset = run.experiment.dataset
    if (
        run.task_kind != "external"
        or binding.run_id != run.pk
        or run.prompt_version_id is not None
        or run.agent_version_id is not None
        or binding.native_config_id != binding.variant_id
        or binding.variant.deleted
        or binding.output_column.deleted
        or not isinstance(identity, dict)
        or _digest(identity) != binding.request_hash
        or identity.get("execution_mode") not in {"http", "eval_only"}
        or (binding.variant.legacy_prompt_config or {}).get("target_type") != "http"
        or binding.variant.experiment_id != run.experiment_id
        or snapshot.experiment_id != run.experiment_id
        or binding.output_column.dataset_id != snapshot.snapshot_dataset_id
        or version.deleted
        or version.dataset_id != dataset.pk
        or version.organization_id != dataset.organization_id
        or version.workspace_id != dataset.workspace_id
        or any(
            identity.get(key) != str(value)
            for key, value in (
                ("snapshot_id", snapshot.pk),
                ("variant_id", binding.variant_id),
                ("native_config_id", binding.native_config_id),
                ("execution_id", binding.execution_id),
                ("output_column_id", binding.output_column_id),
            )
        )
    ):
        raise RunWriteError("HTTP example map does not match its bound run")
    validate_snapshot(snapshot, dataset, run.experiment)
    ancestor, seen = version, set()
    while ancestor.pk != snapshot.dataset_version_id:
        if ancestor.pk in seen:
            raise RunWriteError("HTTP generation ancestry contains a cycle")
        seen.add(ancestor.pk)
        ancestor = DatasetVersion.no_workspace_objects.filter(
            pk=ancestor.parent_version_id,
            dataset=dataset,
            deleted=False,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
        ).first()
        if ancestor is None:
            raise RunWriteError("HTTP generation is not descended from its snapshot")
    entries = identity.get("http_examples")
    if (
        not isinstance(entries, list)
        or not 1 <= len(entries) <= 10000
        or any(not isinstance(entry, dict) for entry in entries)
    ):
        raise RunWriteError("HTTP example map must contain 1 to 10000 members")
    keys = ("snapshot_row_id", "source_row_id", "version_item_id", "example_id")
    ids = [tuple(UUID(_uuid(entry.get(key))) for key in keys) for entry in entries]
    selected = identity.get("snapshot_row_ids")
    if (
        any(len({row[i] for row in ids}) != len(ids) for i in range(4))
        or not isinstance(selected, list)
        or len(selected) != len(ids)
        or any(not isinstance(value, str) for value in selected)
        or set(selected) != {str(row[0]) for row in ids}
        or _planned(run) != {(str(row[3]), 1) for row in ids}
    ):
        raise RunWriteError("HTTP example map must match the exact selected plan")
    members = {
        item.pk: item
        for item in DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version,
            pk__in=[row[2] for row in ids],
            deleted=False,
        )
    }
    rows = {
        row.pk: row
        for row in Row.no_workspace_objects.filter(
            dataset_id=snapshot.snapshot_dataset_id,
            pk__in=[row[0] for row in ids],
            deleted=False,
        )
    }
    # Original anchors and generation captures are independent of live source rows.
    captured = {
        link.snapshot_row_id: link
        for link in (
            NativeExampleBinding.objects.select_related("version_item").filter(
                snapshot=snapshot,
                snapshot_row_id__in=rows,
                version_item__dataset_version_id=snapshot.dataset_version_id,
                version_item__deleted=False,
            )
        )
    }
    result = []
    for entry, (copied, source, member_id, example) in zip(entries, ids, strict=True):
        member, anchor = members.get(member_id), captured.get(copied)
        if anchor is None and member is not None and copied in rows:
            metadata = version.metadata or {}
            capture = metadata.get("http_rows", {}).get(str(copied), {})
            if (
                metadata.get("capture") != "http-append-v1"
                or metadata.get("snapshot_id") != str(snapshot.pk)
                or metadata.get("columns") != snapshot.column_map
                or capture.get("column_map") != snapshot.column_map
                or capture.get("source_row_id") != str(source)
                or member.example_id
                != DatasetVersionItem.example_id_for_legacy_row(source)
                or member.content_hash
                != canonical_content_hash(
                    input={"values": capture.get("values")},
                    expected=None,
                    metadata=capture.get("metadata", {}),
                )
            ):
                raise RunWriteError("HTTP append capture does not match its member")
            anchor = BoundExample(
                source,
                rows[copied],
                member,
                capture.get("row_order"),
            )
        if (
            member is None
            or copied not in rows
            or member.example_id != example
            or member.legacy_row_id != source
            or type(entry.get("row_order")) is not int
            or anchor is None
            or anchor.source_row_id != source
            or anchor.version_item.example_id != example
            or anchor.row_order != entry["row_order"]
            or anchor.version_item.content_hash != member.content_hash
            or entry.get("content_hash") != member.content_hash
            or member.content_hash
            != canonical_content_hash(
                input=member.input,
                expected=member.expected,
                metadata=member.metadata,
            )
        ):
            raise RunWriteError("HTTP example member is unavailable or inconsistent")
        result.append(BoundExample(source, rows[copied], member, entry["row_order"]))
    return result


def run_examples(binding, run) -> list[BoundExample]:
    """Validate complete membership, not the recorder's row-local write lookup."""
    identity = (run.metadata or {}).get("native_identity", {})
    if not isinstance(identity, dict):
        raise RunWriteError("run identity is unavailable")
    if run.task_kind == "external" and "http_examples" in identity:
        return http_version_examples(binding, run)
    if binding.run_id != run.pk or (
        binding.snapshot.dataset_version_id != run.dataset_version_id
    ):
        raise RunWriteError("run requires its original snapshot version or an HTTP map")
    links = snapshot_examples(binding.snapshot)
    planned = {example for example, _ in _planned(run)}
    links = [link for link in links if str(link.version_item.example_id) in planned]
    if {str(link.version_item.example_id) for link in links} != planned:
        raise RunWriteError("native examples do not match the pinned run plan")
    return [
        BoundExample(
            link.source_row_id, link.snapshot_row, link.version_item, link.row_order
        )
        for link in links
    ]


@force_primary()
@transaction.atomic
def persist_snapshot_identity(
    *,
    dataset,
    experiment,
    snapshot_dataset,
    column_mapping,
    row_mapping,
    dataset_version=None,
    lock_source=True,
):
    """Capture copied cells and exact source IDs; never infer identity by order."""
    dataset = live_dataset(dataset, lock=lock_source)
    if experiment.dataset_id != dataset.id or experiment.deleted:
        raise RunWriteError("experiment is not in the snapshot dataset")
    if (
        snapshot_dataset.organization_id != dataset.organization_id
        or snapshot_dataset.workspace_id != dataset.workspace_id
        or snapshot_dataset.deleted
    ):
        raise RunWriteError("snapshot tenant does not match source")
    if NativeExperimentSnapshot.objects.filter(experiment=experiment).exists():
        raise RunWriteError("experiment snapshot identity is already captured")
    if not row_mapping or len(row_mapping) > 10000:
        raise RunWriteError("native snapshot must contain 1 to 10000 rows")
    source_ids = set(row_mapping)
    if Row.no_workspace_objects.filter(
        dataset=dataset, id__in=source_ids, deleted=False
    ).count() != len(source_ids):
        raise RunWriteError("source rows are unavailable")
    rows = {
        row.id: row
        for row in Row.no_workspace_objects.filter(
            dataset=snapshot_dataset,
            id__in=[r.id for r in row_mapping.values()],
            deleted=False,
        )
    }
    if len(rows) != len(row_mapping):
        raise RunWriteError("snapshot rows do not match the source mapping")
    column_map = {str(old): str(new.id) for old, new in column_mapping.items()}
    if Column.no_workspace_objects.filter(
        dataset=snapshot_dataset, id__in=column_map.values(), deleted=False
    ).count() != len(column_map):
        raise RunWriteError("snapshot columns do not match source mapping")
    reverse = {new: old for old, new in column_map.items()}
    values = {row_id: {} for row_id in rows}
    for cell in Cell.no_workspace_objects.filter(
        dataset=snapshot_dataset, row_id__in=rows, column_id__in=reverse, deleted=False
    ):
        values[cell.row_id][reverse[str(cell.column_id)]] = cell.value
    inputs = [
        DatasetVersionItemInput(
            legacy_row_id=source,
            input={"values": values[target.id]},
            metadata=rows[target.id].metadata or {},
        )
        for source, target in row_mapping.items()
    ]
    if dataset_version is None:
        from model_hub.services.dataset_version_native import capture_native_table

        version = create_dataset_version(
            dataset=dataset,
            items=inputs,
            created_by=experiment.user,
            metadata={
                "capture": "native-snapshot-v1",
                "columns": column_map,
                "table_schema": capture_native_table(
                    dataset,
                    column_mapping,
                    row_mapping,
                ),
            },
            lock_dataset=lock_source,
        )
    else:
        version = DatasetVersion.no_workspace_objects.filter(
            pk=dataset_version.pk,
            dataset=dataset,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            deleted=False,
        ).first()
        if version is None:
            raise RunWriteError("requested dataset version is unavailable")
    members = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version,
            legacy_row_id__in=source_ids,
            deleted=False,
        )
    )
    by_source = {item.legacy_row_id: item for item in members}
    if len(members) != len(source_ids) or len(by_source) != len(source_ids):
        raise RunWriteError("version does not contain an exact source-example map")
    for item in inputs:
        member = by_source[item.legacy_row_id]
        if (
            member.input != item.input
            or member.expected != item.expected
            or member.metadata != item.metadata
        ):
            raise RunWriteError(
                "requested version does not match captured execution inputs"
            )
    snapshot = NativeExperimentSnapshot.objects.create(
        experiment=experiment,
        snapshot_dataset=snapshot_dataset,
        dataset_version=version,
        column_map=column_map,
    )
    NativeExampleBinding.objects.bulk_create(
        [
            NativeExampleBinding(
                snapshot=snapshot,
                source_row_id=source,
                snapshot_row_id=target.id,
                version_item=by_source[source],
                row_order=rows[target.id].order,
            )
            for source, target in row_mapping.items()
        ]
    )
    # Composition: JSONField gets JSON, never a version identity dataclass.
    identities = [
        SnapshotIdentity(
            source, target.id, by_source[source].example_id, by_source[source].id
        ).to_json()
        for source, target in row_mapping.items()
    ]
    metadata = dict(experiment.run_metadata or {})
    metadata["native_snapshot"] = {
        "dataset_version_id": str(version.id),
        "identities": identities,
    }
    experiment.run_metadata = metadata
    experiment.save(update_fields=["run_metadata"])
    return snapshot


def _settings(requested, effective):
    """Validate a native run's settings: trials, concurrency, spend cap, reducer."""
    allowed = {"trials", "concurrency", "trial_reducer"}
    if not isinstance(effective, dict) or set(effective) - allowed - {
        SPEND_CAP_LIMIT_KEY
    }:
        raise RunWriteError("effective settings must contain only enforced S1 settings")
    if (
        type(effective.get("trials")) is not int
        or effective["trials"] < 1
        or effective["trials"] > 10
    ):
        raise RunWriteError("effective trials must be an integer between 1 and 10")
    if "concurrency" in effective and (
        type(effective["concurrency"]) is not int or effective["concurrency"] < 1
    ):
        raise RunWriteError("effective concurrency must be a positive integer")
    if "trial_reducer" in effective:
        refusal = reducer_refusal(effective["trial_reducer"], effective["trials"])
        if refusal:
            raise RunWriteError(refusal)
    requested = {} if requested is None else requested
    if not isinstance(requested, dict) or set(requested) - allowed:
        raise RunWriteError("requested settings contain unsupported S1 fields")
    if any(
        (key != "trial_reducer" and type(value) is not int)
        or effective.get(key) != value
        for key, value in requested.items()
    ):
        raise RunWriteError("requested settings cannot be silently downgraded")
    return dict(requested), dict(effective)


def validate_snapshot(snapshot, dataset, experiment):
    version, copied = snapshot.dataset_version, snapshot.snapshot_dataset
    if (
        version.deleted
        or version.dataset_id != dataset.id
        or version.organization_id != dataset.organization_id
        or version.workspace_id != dataset.workspace_id
        or copied.deleted
        or copied.organization_id != dataset.organization_id
        or copied.workspace_id != dataset.workspace_id
        or experiment.snapshot_dataset_id != copied.id
    ):
        raise RunWriteError("native snapshot/version is unavailable or inconsistent")


def native_evaluator_definition(metric, version):
    """Hash execution-affecting fields, not mutable default/version selectors.

    Private binding/config values are never copied into the public run metadata.
    Older versions may use live fallback fields; changing one then fails closed.
    """
    template = metric.template
    return _digest(
        {
            "version": {
                key: getattr(version, key, None)
                for key in (
                    "config_snapshot",
                    "prompt_messages",
                    "criteria",
                    "model",
                    "output_type_normalized",
                    "pass_threshold",
                    "choice_scores",
                    "error_localizer_enabled",
                    "eval_tags",
                )
            },
            "fallback": {
                key: getattr(template, key, None)
                for key in (
                    "name",
                    "owner",
                    "eval_type",
                    "template_type",
                    "config",
                    "criteria",
                    "choices",
                    "multi_choice",
                    "choice_scores",
                    "output_type_normalized",
                    "pass_threshold",
                    "error_localizer_enabled",
                    "eval_tags",
                )
            },
            "binding": {
                "config": metric.config,
                "model": metric.model,
                "kb_id": str(metric.kb_id) if metric.kb_id else None,
                "error_localizer": metric.error_localizer,
            },
        }
    )


def _http_output_ancestors(snapshot, links):
    """Only the captured generation and its immutable ancestors can supply output."""
    versions = {link.version_item.dataset_version_id for link in links}
    if len(versions) != 1:
        raise RunWriteError("HTTP scoring requires one captured generation")
    current, seen = next(iter(versions)), set()
    original = snapshot.dataset_version
    while current not in seen:
        seen.add(current)
        version = DatasetVersion.no_workspace_objects.filter(
            pk=current,
            deleted=False,
            dataset_id=original.dataset_id,
            organization_id=original.organization_id,
            workspace_id=original.workspace_id,
        ).first()
        if version is None:
            break
        if current == original.pk:
            return seen
        current = version.parent_version_id
    raise RunWriteError("HTTP output generation has invalid ancestry")


def _stored_outputs(snapshot, variant, output, examples):
    """The finished items of ended runs that hold this output of ``examples``."""
    from model_hub.models.experiments import ExperimentRunItem

    return ExperimentRunItem.no_workspace_objects.filter(
        run__native_binding__snapshot=snapshot,
        run__native_binding__variant=variant,
        run__native_binding__output_column=output,
        run__experiment_id=snapshot.experiment_id,
        run__deleted=False,
        run__completed_at__isnull=False,
        example_id__in=examples,
        trial_number=1,
        status__in=["completed", "failed", "skipped"],
        deleted=False,
    )


def rows_with_stored_output(snapshot, variant, output):
    """The snapshot rows of a prompt variant that have an output to score.

    A stopped run, or a fix tried on some rows, leaves the others without one:
    native_output_sources refuses a selection that names such a row.
    """
    rows = {
        str(link.version_item.example_id): str(link.snapshot_row_id)
        for link in snapshot_examples(snapshot)
    }
    stored = _stored_outputs(snapshot, variant, output, rows).filter(
        run__dataset_version_id=snapshot.dataset_version_id
    )
    return {
        rows[str(example)]
        for example in stored.values_list("example_id", flat=True).distinct()
    }


def native_output_sources(
    snapshot, variant, output, links, *, pinned=None, parent_runs=None
):
    """Resolve actual terminal output receipts at admission, or exact pins later.

    No Cell read, row-order join or worker-side latest-run lookup is permitted.
    Several selected rows may legitimately reference different previous runs.
    """
    from model_hub.services.experiment_run_writes import _RUN_KEY

    examples = {
        str(link.version_item.example_id): str(link.snapshot_row_id) for link in links
    }
    link_of = {str(link.snapshot_row_id): link for link in links}
    candidates = _stored_outputs(snapshot, variant, output, examples).select_related(
        "run__native_binding"
    )
    http_links = None
    http_parents = {}
    if (variant.legacy_prompt_config or {}).get("target_type") == "http":
        # A cancelled scoring child is not a replacement HTTP output receipt.
        http_links = {str(link.snapshot_row_id): link for link in links}
        candidates = candidates.filter(
            run__dataset_version_id__in=_http_output_ancestors(snapshot, links),
            run__task_kind="external",
            run__metadata__native_identity__execution_mode__in=(
                ["http", "eval_only"]
                if pinned is not None or parent_runs is not None
                else ["http"]
            ),
        )
    else:
        candidates = candidates.filter(
            run__dataset_version_id=snapshot.dataset_version_id
        )
    if parent_runs is not None:
        if set(parent_runs) != set(examples.values()):
            raise RunWriteError("eval-only parent rows do not match the selection")
        candidates = candidates.filter(run_id__in=set(parent_runs.values()))
    if pinned is not None:
        if set(pinned) != set(examples.values()):
            raise RunWriteError("eval-only source rows do not match the pinned plan")
        candidates = candidates.filter(
            id__in=[ref["item_id"] for ref in pinned.values()]
        )
    result = {}
    for item in candidates.order_by("example_id", "-run__ordinal").iterator(
        chunk_size=256
    ):
        row_id = examples[str(item.example_id)]
        if parent_runs is not None and str(item.run_id) != parent_runs[row_id]:
            continue
        if row_id in result:
            continue
        if http_links is not None:
            if item.run_id not in http_parents:
                validate_run_references(
                    item.run.native_binding,
                    item.run,
                    item.run.experiment.dataset,
                    retired_ok=True,
                )
                http_parents[item.run_id] = {
                    str(link.snapshot_row_id): link
                    for link in run_examples(item.run.native_binding, item.run)
                }
            parent = http_parents[item.run_id].get(row_id)
            target = http_links[row_id]
            if parent is None or any(
                getattr(parent.version_item, field)
                != getattr(target.version_item, field)
                for field in (
                    "example_id",
                    "legacy_row_id",
                    "input",
                    "expected",
                    "metadata",
                    "content_hash",
                    "external_id",
                    "source_trace_id",
                    "source_span_id",
                )
            ):
                raise RunWriteError("HTTP output member content or lineage changed")
        identity = (item.run.metadata or {}).get("native_identity", {})
        if (parent_runs is not None or pinned is not None) and (
            identity.get("snapshot_id") != str(snapshot.id)
            or identity.get("variant_id") != str(variant.id)
            or identity.get("output_column_id") != str(output.id)
            or identity.get("native_config_id")
            != str(item.run.native_binding.native_config_id)
            or identity.get("execution_id") != str(item.run.native_binding.execution_id)
            or not identity.get("native_config_hash")
        ):
            raise RunWriteError("selected output producer identity is inconsistent")
        receipt = (item.metadata or {}).get(_RUN_KEY, {}).get("result_receipt", {})
        if (
            not receipt.get("payload_hash")
            or _digest(identity) != item.run.native_binding.request_hash
            or item.input != link_of[row_id].version_item.input
            or item.expected != link_of[row_id].version_item.expected
        ):
            raise RunWriteError("eval-only output has no immutable receipt identity")
        verified_prompt_evidence(item)
        ref = {
            "run_id": str(item.run_id),
            "item_id": str(item.id),
            "receipt_hash": receipt["payload_hash"],
            "status": item.status,
            "output_hash": _digest({"output": item.output, "error": item.error}),
            "native_config_hash": identity.get(
                "selected_producer_config_hash", identity.get("native_config_hash")
            ),
        }
        if item.run.task_kind == "graph":
            from model_hub.services.stored_graph_evaluations import graph_outputs

            ref["graph_outputs_hash"] = _digest(graph_outputs(item))
        if pinned is not None and ref != pinned[row_id]:
            raise RunWriteError("eval-only output receipt changed after admission")
        result[row_id] = ref
        if len(result) == len(examples):
            break
    if set(result) != set(examples.values()):
        raise RunWriteError(
            "eval-only requires a terminal canonical output for every selected row"
        )
    return result


def _evaluation_needs_producer_prompt(config):
    """Match native evaluator mapping and dynamic-config prompt references."""
    import re

    def needs(value, mapping=False):
        if isinstance(value, dict):
            return any(
                needs(item, mapping)
                for key, item in value.items()
                if not (mapping and key == "call_type")
            )
        if isinstance(value, (list, tuple)):
            return any(needs(item, mapping) for item in value)
        if not isinstance(value, str):
            return False
        return (mapping and value.lower() == "prompt_chain") or any(
            ref.lower() == "prompt_chain" for ref in re.findall(r"\{\{(.*?)\}\}", value)
        )

    config = config or {}
    return needs(config.get("mapping", {}), True) or needs(config.get("config", {}))


def native_evaluator_version(
    metric, dataset, workspace_id, *, recorded=None, retired_ok=False
):
    from model_hub.models.evals_metric import EvalTemplateVersion

    template = metric.template
    system = (
        template.owner == "system"
        and template.organization_id is None
        and template.workspace_id is None
    )
    if (template.deleted and not retired_ok) or (
        not system
        and (
            template.organization_id != dataset.organization_id
            or template.workspace_id not in (None, workspace_id)
        )
    ):
        raise RunWriteError("native evaluator template is unavailable in this tenant")
    versions = (
        EvalTemplateVersion._base_manager.all()
        if retired_ok
        else EvalTemplateVersion.no_workspace_objects.filter(deleted=False)
    )
    if recorded is None:
        # A built-in evaluator is seeded without a saved version. It still admits
        # the run, pinned by its definition: every organization shares it, so no
        # version row is written for it here.
        pin = recorded_version(metric, dataset.organization_id, workspace_id)
    elif pins_definition(recorded):
        pin = recorded_definition(template, recorded)
    else:
        pin = versions.filter(pk=recorded["evaluator_version_id"]).first()
    if (
        pin is None
        or (pin.deleted and not retired_ok)
        or pin.eval_template_id != template.id
        or pin.organization_id not in (None, dataset.organization_id)
        or pin.workspace_id not in (None, workspace_id)
    ):
        raise RunWriteError("native evaluator version is unavailable in this tenant")
    return pin


def native_evaluator_pins(
    metrics,
    dataset,
    snapshot,
    *,
    pinned=None,
    workspace=None,
    check_definition=False,
    retired_ok=False,
):
    """Validate native snapshot membership and tenant pins, including on replay.

    retired_ok is for reads of an existing pin only: a soft-deleted metric,
    template or pinned version stays readable (retired); every scope and
    membership check still applies.
    """
    from model_hub.services.evaluator_comparison_identity import (
        finalize_comparison_identities,
        with_comparison_identity,
    )
    from model_hub.utils.eval_list import derive_output_type

    scope = native_workspace(dataset, workspace.pk if workspace else None)
    workspace_id = scope.pk if scope else None
    previous = (
        {entry["metric_id"]: entry for entry in pinned} if pinned is not None else {}
    )
    if pinned is not None and set(previous) != {str(metric.id) for metric in metrics}:
        raise RunWriteError("native evaluator membership changed")
    result = []
    for metric in metrics:
        if (
            (metric.deleted and not retired_ok)
            or metric.dataset_id not in (dataset.id, snapshot.snapshot_dataset_id)
            or metric.organization_id not in (None, dataset.organization_id)
            or metric.workspace_id not in (None, workspace_id)
            or (
                metric.dataset_id == snapshot.snapshot_dataset_id
                and metric.source_id != str(snapshot.experiment_id)
            )
        ):
            raise RunWriteError("native evaluator is not in this experiment snapshot")
        pin = native_evaluator_version(
            metric,
            dataset,
            workspace_id,
            recorded=previous[str(metric.id)] if pinned is not None else None,
            retired_ok=retired_ok,
        )
        template = metric.template
        definition_hash = native_evaluator_definition(metric, pin)
        if pinned is not None and check_definition:
            saved = previous[str(metric.id)]
            if (
                saved.get("binding_config") != {"sha256": _digest(metric.config)}
                or saved.get("binding_model") != {"sha256": _digest(metric.model)}
                or (
                    saved.get("definition_hash") is not None
                    and saved["definition_hash"] != definition_hash
                )
            ):
                raise RunWriteError(
                    "native evaluator definition changed after admission"
                )
        # External snapshot direction wins, then an explicit boolean declared
        # on the binding's run_config/config or version snapshot.
        config = pin.config_snapshot
        external = config.get("external") if isinstance(config, dict) else None
        direction = (
            external.get("higher_is_better") if isinstance(external, dict) else None
        )
        if type(direction) is not bool:
            direction = declared_higher_is_better(metric.config, version=pin)
        result.append(
            previous[str(metric.id)]
            if pinned is not None
            else {
                "definition_hash": definition_hash,
                "metric_id": str(metric.id),
                "evaluator_version_id": str(pin.id),
                # A reference, computed from this same row: the definition
                # values themselves never go into the run pin.
                "definition_sha256": definition_sha256(pin),
                "template_id": str(template.id),
                "version_number": pin.version_number,
                **({DEFINITION_SOURCE: DEFINITION} if is_definition(pin) else {}),
                "binding_config": {"sha256": _digest(metric.config)},
                "binding_model": {"sha256": _digest(metric.model)},
                # A version saved before its type was recorded runs with the
                # evaluator's, so that says how its results compare.
                "output_type_normalized": pin.output_type_normalized
                or derive_output_type(template),
                "pass_threshold": pin.pass_threshold,
                "choice_scores": pin.choice_scores,
                **({"higher_is_better": direction} if type(direction) is bool else {}),
                # Decided once, at admission: the recorded version is the metric's
                # own live pin (it runs as a version), not a default resolved for
                # an unpinned metric or a deleted pin (the live template runs).
                "explicit_pin": bool(
                    metric.pinned_version_id is not None
                    and str(metric.pinned_version_id) == str(pin.id)
                    and not pin.deleted
                ),
            }
        )
        if pinned is None:
            result[-1] = with_comparison_identity(result[-1], metric, pin, dataset)
    if pinned is None:
        return finalize_comparison_identities(result)
    return result


def validate_run_references(binding, run, dataset, *, retired_ok=False):
    """Recheck live target/evaluator references without re-resolving version pins.

    Readers pass retired_ok=True so a soft-deleted evaluator's pin stays
    readable; writers (recording) keep the default and still need a live one.
    """
    from agent_playground.models.graph_version import GraphVersion
    from model_hub.models.evals_metric import UserEvalMetric
    from model_hub.models.run_prompt import PromptVersion

    if run.task_kind == "external":
        from model_hub.services.http_run_recording import validate_http_binding

        return validate_http_binding(binding, run, dataset, retired_ok=retired_ok)
    payload = (run.metadata or {}).get("native_identity", {})
    if not isinstance(payload, dict) or _digest(payload) != binding.request_hash:
        raise RunWriteError("native authorization evidence is inconsistent")
    scope = native_workspace(dataset, payload.get("authorization_workspace_id"))
    cls = ExperimentPromptConfig if run.task_kind == "prompt" else ExperimentAgentConfig
    if not cls.no_workspace_objects.filter(
        pk=binding.native_config_id,
        experiment_dataset_id=binding.variant_id,
        deleted=False,
    ).exists():
        raise RunWriteError("native configuration is unavailable")
    prompt = (
        PromptVersion.no_workspace_objects.filter(
            pk=run.prompt_version_id, deleted=False
        ).first()
        if run.prompt_version_id
        else None
    )
    agent = (
        GraphVersion.no_workspace_objects.filter(
            pk=run.agent_version_id, deleted=False
        ).first()
        if run.agent_version_id
        else None
    )
    _task_snapshot(
        task_kind=run.task_kind,
        prompt_version=prompt,
        agent_version=agent,
        organization_id=dataset.organization_id,
        workspace_id=scope.pk if scope else None,
        default_workspace=bool(scope and scope.is_default),
    )
    metric_ids = [pin["metric_id"] for pin in run.evaluator_versions]
    source = (
        UserEvalMetric._base_manager.all()
        if retired_ok
        else UserEvalMetric.no_workspace_objects.filter(deleted=False)
    )
    metrics = list(source.select_related("template").filter(id__in=metric_ids))
    native_evaluator_pins(
        metrics,
        dataset,
        binding.snapshot,
        pinned=run.evaluator_versions,
        workspace=scope,
        retired_ok=retired_ok,
    )


@force_primary()
@transaction.atomic
def bind_native_run(
    *,
    dataset,
    experiment,
    variant,
    execution_id,
    output_column,
    created_by,
    effective_settings,
    requested_settings=None,
    authorized_workspace=None,
    snapshot_row_ids=None,
    evaluator_metric_ids=None,
    eval_only=False,
    evaluator_rows=None,
    parent_sources=None,
    graph_plan=None,
    evaluator_version_ids=None,
    carried_snapshot_row_ids=None,
):
    """Return a draft canonical run. It queues ONLY after confirmed admission.

    execution_id must be persisted in admission intent and reused on retries;
    a genuinely new execution receives a new UUID. Variant/config/output IDs
    are never accepted as the canonical run ID.
    """
    from model_hub.services.native_run_projection import sanitize_config

    dataset = live_dataset(dataset, lock=True)
    if authorized_workspace is not None and not getattr(
        authorized_workspace, "pk", None
    ):
        raise RunWriteError("authorized workspace must be persisted")
    scope = native_workspace(
        dataset, getattr(authorized_workspace, "pk", None), actor=created_by
    )
    experiment = (
        ExperimentsTable.no_workspace_objects.select_for_update()
        .filter(
            id=experiment.pk,
            dataset=dataset,
            deleted=False,
        )
        .first()
    )
    if experiment is None:
        raise RunWriteError("experiment was not found in the authorized dataset")
    snapshot = (
        NativeExperimentSnapshot.objects.select_related(
            "dataset_version",
            "snapshot_dataset",
        )
        .filter(experiment=experiment)
        .first()
    )
    if snapshot is None:
        raise RunWriteError("native identity was not recorded at snapshot creation")
    validate_snapshot(snapshot, dataset, experiment)
    links = snapshot_examples(snapshot)
    # Validate the complete immutable map first; an explicit subset only narrows
    # which of its examples this run expects, never what is validated.
    selected_rows = None
    if snapshot_row_ids is not None:
        if not isinstance(snapshot_row_ids, (list, tuple)) or not snapshot_row_ids:
            raise RunWriteError("native explicit row subset must be nonempty")
        selected_rows = sorted(str(UUID(_uuid(value))) for value in snapshot_row_ids)
        chosen = set(selected_rows)
        if len(chosen) != len(selected_rows):
            raise RunWriteError("native explicit row subset contains duplicate rows")
        if chosen - {str(link.snapshot_row_id) for link in links}:
            raise RunWriteError(
                "native explicit row subset is outside the immutable snapshot"
            )
        links = [link for link in links if str(link.snapshot_row_id) in chosen]
    carried_rows = None
    if carried_snapshot_row_ids:
        # Carried rows stay in the run's plan (they get terminal items) but are
        # never dispatched; they must be rows of this run's own example set.
        carried_rows = sorted(str(UUID(_uuid(v))) for v in carried_snapshot_row_ids)
        if len(set(carried_rows)) != len(carried_rows) or set(carried_rows) - {
            str(link.snapshot_row_id) for link in links
        }:
            raise RunWriteError("native carried rows are outside this run's examples")
    variant = ExperimentDatasetTable.no_workspace_objects.filter(
        id=variant.pk,
        experiment=experiment,
        deleted=False,
    ).first()
    if variant is None:
        raise RunWriteError("variant was not found in the experiment")
    output = Column.no_workspace_objects.filter(
        id=output_column.pk,
        dataset_id=snapshot.snapshot_dataset_id,
        experiments_dataset_column=variant,
        deleted=False,
    ).first()
    if output is None or str(output.id) in snapshot.column_map.values():
        raise RunWriteError("output column must belong to this variant and snapshot")
    prompts = list(
        ExperimentPromptConfig.no_workspace_objects.select_related(
            "prompt_version",
            "prompt_template",
        ).filter(experiment_dataset=variant, deleted=False)
    )
    agents = list(
        ExperimentAgentConfig.no_workspace_objects.select_related(
            "graph_version",
            "graph",
        ).filter(experiment_dataset=variant, deleted=False)
    )
    if len(prompts) + len(agents) != 1:
        raise RunWriteError("variant must have exactly one live prompt or graph config")
    native = (prompts or agents)[0]
    task_kind = "prompt" if prompts else "graph"
    if prompts and (
        native.prompt_version_id is None
        or native.prompt_template_id != native.prompt_version.original_template_id
    ):
        raise RunWriteError("prompt variant requires its immutable prompt version")
    if agents and native.graph_version.graph_id != native.graph_id:
        raise RunWriteError("graph variant version does not belong to its graph")
    if agents and parent_sources:
        parent_ids = {ref["run_id"] for ref in parent_sources.values()}
        from agent_playground.models.graph_version import GraphVersion

        parent = (
            NativeRunBinding.objects.select_related("run")
            .filter(
                run_id__in=parent_ids,
                snapshot=snapshot,
                variant=variant,
                output_column=output,
            )
            .first()
        )
        if len(parent_ids) != 1 or parent is None or not parent.run.agent_version_id:
            raise RunWriteError("Selected graph producer identity is unavailable")
        version = GraphVersion.no_workspace_objects.filter(
            pk=parent.run.agent_version_id,
            deleted=False,
        ).first()
        if version is None:
            raise RunWriteError("Selected graph producer identity is unavailable")
        # Request-local only: the child describes the selected producer, not a
        # newer graph configuration that this scoring request never executes.
        # _task_snapshot below still validates its tenant and graph ownership.
        native.graph_version = version
        native.graph_id = version.graph_id
    _task_snapshot(
        task_kind=task_kind,
        prompt_version=native.prompt_version if prompts else None,
        agent_version=native.graph_version if agents else None,
        organization_id=dataset.organization_id,
        workspace_id=scope.pk if scope else None,
        default_workspace=bool(scope and scope.is_default),
    )
    if graph_plan is not None:
        from model_hub.services.experiment_submit import native_graph_plan

        if (
            not agents
            or eval_only
            or graph_plan != native_graph_plan(native, snapshot, workspace=scope)
            or str(output.id) not in graph_plan["terminal_column_ids"]
        ):
            raise RunWriteError(
                "native graph definition/output plan does not match the admitted target"
            )
    requested, effective = _settings(requested_settings, effective_settings)
    if eval_only and effective["trials"] != 1:
        raise RunWriteError("eval-only scoring requires a single trial")
    resolved = native_prompt_config(native) if prompts else None
    raw_config = (
        {
            "model": {
                "name": resolved["model"],
                "params": {**resolved["model_config"], **resolved["model_params"]},
            },
            "tools": resolved["configuration"].get("tools", []),
        }
        if prompts
        else {
            "agent": {
                "id": str(native.graph_id),
                "version_id": str(native.graph_version_id),
            }
        }
    )
    config_hash = native_config_hash(native, prompt=bool(prompts), resolved=resolved)
    config = sanitize_config(raw_config)
    execution_id = UUID(_uuid(execution_id))
    selected_parent = None
    admission_id = execution_id
    if parent_sources is not None:
        parents = {ref["run_id"] for ref in parent_sources.values()}
        if not eval_only or len(parents) != 1:
            raise RunWriteError("selected evaluation requires exactly one parent run")
        selected_parent = str(UUID(_uuid(parents.pop())))
        execution_id = uuid5(admission_id, f"native-evaluation:{selected_parent}")
    run_id = uuid5(NAMESPACE_URL, f"futureagi:native-run:{variant.id}:{execution_id}")
    # A deleted evaluation stays in the experiment's membership table; a new
    # run evaluates only the live ones, and refuses in plain words when none is left.
    members = experiment.user_eval_template_ids.through.objects.filter(
        experimentstable_id=experiment.pk,
    )
    metric_ids = list(
        members.filter(userevalmetric__deleted=False).values_list(
            "userevalmetric_id", flat=True
        )
    )
    if evaluator_metric_ids is None and not metric_ids and members.exists():
        raise RunWriteError(
            "Every evaluation on this experiment was deleted. "
            "Add an evaluation, then run the experiment again."
        )
    if evaluator_metric_ids is not None:
        selected_metrics = sorted({_uuid(value) for value in evaluator_metric_ids})
        if not selected_metrics or set(selected_metrics) - {
            str(value) for value in metric_ids
        }:
            raise RunWriteError(
                "native evaluator selectors are outside this experiment"
            )
        metric_ids = selected_metrics
    metrics = list(
        UserEvalMetric.no_workspace_objects.filter(id__in=metric_ids).order_by("id")
    )
    if len(metrics) != len(metric_ids):
        raise RunWriteError("native evaluator membership is unavailable")
    selected_versions = {
        _uuid(key): _uuid(value) for key, value in (evaluator_version_ids or {}).items()
    }
    if selected_versions:
        if not eval_only or set(selected_versions) - {str(m.id) for m in metrics}:
            raise RunWriteError("Version selections are outside this scoring request")
        # These ORM instances are request-local. Never save the selection to the
        # reusable binding: only the new run's immutable pin adopts the version.
        for metric in metrics:
            if str(metric.id) in selected_versions:
                metric.pinned_version = native_evaluator_version(
                    metric,
                    dataset,
                    scope.pk if scope else None,
                    recorded={
                        "evaluator_version_id": selected_versions[str(metric.id)]
                    },
                )
    evaluation_sources = {}
    evidence = []
    if evaluator_rows is not None:
        if (
            not eval_only
            or not isinstance(evaluator_rows, dict)
            or set(evaluator_rows) != {str(link.snapshot_row_id) for link in links}
            or any(
                not isinstance(ids, list)
                or not ids
                or len(ids) != len(set(ids))
                or set(ids) - {str(metric.id) for metric in metrics}
                for ids in evaluator_rows.values()
            )
        ):
            raise RunWriteError(
                "native per-row evaluator selection is outside the pinned plan"
            )
        evaluator_rows = {
            row: sorted(ids) for row, ids in sorted(evaluator_rows.items())
        }
    if eval_only:
        if not metrics:
            raise RunWriteError("eval-only requires at least one selected evaluator")
        previous_binding = (
            NativeRunBinding.objects.select_related("run")
            .filter(variant=variant, execution_id=execution_id)
            .first()
        )
        previous_sources = (
            previous_binding.run.metadata.get("native_identity", {}).get(
                "evaluation_sources"
            )
            if previous_binding
            else None
        )
        if (
            previous_sources is not None
            and parent_sources is not None
            and previous_sources != parent_sources
        ):
            raise RunWriteError("eval-only selected output changed on replay")
        evaluation_sources = native_output_sources(
            snapshot,
            variant,
            output,
            links,
            pinned=previous_sources if previous_sources is not None else parent_sources,
        )
        older_producer = any(
            ref["native_config_hash"] != config_hash
            for ref in evaluation_sources.values()
        )
        if older_producer and parent_sources is None:
            raise RunWriteError(
                "eval-only output was produced by a different prompt configuration"
            )
        if agents and selected_parent:
            parent = NativeRunBinding.objects.select_related("run").get(
                run_id=selected_parent,
                snapshot=snapshot,
                variant=variant,
                output_column=output,
            )
            graph_plan = parent.run.metadata["native_identity"].get("graph_plan")
            if not graph_plan:
                raise RunWriteError("Selected graph has no immutable output plan")
        needs_producer_prompt = any(
            _evaluation_needs_producer_prompt(metric.config) for metric in metrics
        )
        from model_hub.models.experiments import ExperimentRunItem

        evidence = [
            verified_prompt_evidence(item)
            for item in ExperimentRunItem.no_workspace_objects.select_related(
                "run"
            ).filter(pk__in=[ref["item_id"] for ref in evaluation_sources.values()])
        ]
        if agents and selected_parent:
            from model_hub.services.stored_graph_evaluations import graph_outputs

            terminals = [
                terminal
                for item in ExperimentRunItem.no_workspace_objects.select_related(
                    "run"
                ).filter(pk__in=[ref["item_id"] for ref in evaluation_sources.values()])
                for terminal in graph_outputs(item).values()
            ]
            if needs_producer_prompt and any(t["messages"] is None for t in terminals):
                raise RunWriteError(
                    "Selected graph did not record its terminal prompts"
                )
            # Graph terminals supply their own observed prompts, not an EPC.
            needs_producer_prompt = False
        if needs_producer_prompt and (
            len(evidence) != len(evaluation_sources) or any(e is None for e in evidence)
        ):
            raise RunWriteError(
                "this evaluator needs the run's original prompt settings, "
                "which weren't recorded; re-run the experiment to score it "
                "with its current configuration"
            )
    producer_evidence = next((e for e in evidence if e is not None), None)
    payload = {
        **(
            {
                "admission_id": str(admission_id),
                "selected_parent_run_id": selected_parent,
                "stored_evidence_only": not needs_producer_prompt,
                **(
                    {
                        "selected_producer_prompt_version_id": producer_evidence[
                            "prompt_version_id"
                        ]
                    }
                    if producer_evidence is not None
                    else {}
                ),
                # A scoring child is not a new producer. Preserve this across
                # later selections so prompt-aware scoring cannot lose its guard.
                "selected_producer_config_hash": next(
                    iter(evaluation_sources.values())
                )["native_config_hash"],
            }
            if selected_parent is not None
            else {}
        ),
        **(
            {"execution_mode": "graph", "graph_plan": graph_plan}
            if graph_plan is not None
            else {}
        ),
        **(
            {"execution_mode": "eval_only", "evaluation_sources": evaluation_sources}
            if eval_only
            else {}
        ),
        **({"evaluator_rows": evaluator_rows} if evaluator_rows is not None else {}),
        "variant_id": str(variant.id),
        "native_config_id": str(native.id),
        "output_column_id": str(output.id),
        "execution_id": str(execution_id),
        "output_column_name": output.name,
        "output_column_type": output.data_type,
        "snapshot_id": str(snapshot.id),
        "requested_settings": requested,
        "effective_settings": effective,
        "config": config,
        "native_config_hash": config_hash,
        "authorization_workspace_id": str(scope.pk) if scope else None,
        **({"evaluator_version_ids": selected_versions} if selected_versions else {}),
        "evaluator_metric_ids": [str(metric.id) for metric in metrics],
        "evaluator_config_hash": _digest(
            [
                {"id": str(metric.id), "config": metric.config, "model": metric.model}
                for metric in metrics
            ]
        ),
        "policy_hash": _digest(experiment.run_policy or {}),
        **({"snapshot_row_ids": selected_rows} if selected_rows is not None else {}),
        **(
            {"carried_snapshot_row_ids": carried_rows}
            if carried_rows is not None
            else {}
        ),
    }
    digest = _digest(payload)
    existing = (
        NativeRunBinding.objects.select_for_update()
        .filter(
            variant=variant,
            execution_id=execution_id,
        )
        .first()
    )
    if existing and existing.request_hash != digest:
        raise RunWriteError("native execution is already bound to a different request")
    pins = native_evaluator_pins(
        metrics,
        dataset,
        snapshot,
        pinned=existing.run.evaluator_versions if existing else None,
        workspace=scope,
    )
    run = create_experiment_run(
        run_id=run_id,
        dataset_version=snapshot.dataset_version,
        created_by=created_by,
        task_kind=task_kind,
        experiment=experiment,
        expected_items=[
            (link.version_item.example_id, trial)
            for link in links
            for trial in range(1, effective["trials"] + 1)
        ],
        prompt_version=native.prompt_version if prompts else None,
        agent_version=native.graph_version if agents else None,
        evaluator_metrics=(),
        model_config=config,
        metadata={
            "name": native.name,
            "native_identity": payload,
            **(
                {"kind": "quick_test"}
                if (experiment.run_metadata or {}).get("kind") == "quick_test"
                else {}
            ),
        },
        **(
            {"authorized_workspace": scope}
            if dataset.workspace_id is None and scope
            else {}
        ),
    )
    if existing:
        if existing.run_id != run.id:
            raise RunWriteError("canonical run identity is inconsistent")
        return run
    # This is still the same creation transaction, before any dispatch or item.
    # The existing external helper cannot accept snapshot-scoped native metrics.
    run.evaluator_versions = pins
    run.full_clean()
    run.save(update_fields=["evaluator_versions", "updated_at"])
    NativeRunBinding.objects.create(
        run=run,
        snapshot=snapshot,
        variant=variant,
        execution_id=execution_id,
        native_config_id=native.id,
        output_column=output,
        requested_settings=requested,
        effective_settings=effective,
        config=config,
        request_hash=digest,
    )
    return run
