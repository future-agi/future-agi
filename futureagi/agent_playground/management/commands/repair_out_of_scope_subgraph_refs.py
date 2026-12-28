"""Inspect and clear stored subgraph references outside the owning graph's scope.

Defaults to a read-only dry run that prints counts and non-sensitive UUIDs only.
Pass ``--apply`` to clear out-of-scope ``Node.ref_graph_version`` and dependent
``Port.ref_port`` links in bounded transactions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone

from agent_playground.models.node import Node
from agent_playground.models.port import Port

DEFAULT_BATCH_SIZE = 500


@dataclass(frozen=True)
class OutOfScopeRef:
    node_id: UUID
    owner_graph_id: UUID
    ref_graph_version_id: UUID
    ref_graph_id: UUID


def is_subgraph_ref_in_scope(
    *,
    owner_org_id: UUID | None,
    owner_workspace_id: UUID | None,
    ref_org_id: UUID | None,
    ref_workspace_id: UUID | None,
    ref_is_template: bool,
) -> bool:
    """Return whether a subgraph link matches the owning graph's scope rules."""
    if ref_is_template:
        return True
    if owner_org_id is None:
        return False
    return ref_org_id == owner_org_id and ref_workspace_id == owner_workspace_id


def find_out_of_scope_subgraph_refs(
    *, batch_size: int = DEFAULT_BATCH_SIZE
) -> list[OutOfScopeRef]:
    """Scan live subgraph links and collect those outside their owning graph scope."""
    rows = (
        Node.no_workspace_objects.using("default")
        .filter(ref_graph_version__isnull=False)
        .order_by("id")
        .values_list(
            "id",
            "graph_version__graph_id",
            "graph_version__graph__organization_id",
            "graph_version__graph__workspace_id",
            "ref_graph_version_id",
            "ref_graph_version__graph_id",
            "ref_graph_version__graph__organization_id",
            "ref_graph_version__graph__workspace_id",
            "ref_graph_version__graph__is_template",
        )
        .iterator(chunk_size=batch_size)
    )
    out_of_scope: list[OutOfScopeRef] = []
    for (
        node_id,
        owner_graph_id,
        owner_org_id,
        owner_workspace_id,
        ref_graph_version_id,
        ref_graph_id,
        ref_org_id,
        ref_workspace_id,
        ref_is_template,
    ) in rows:
        if not is_subgraph_ref_in_scope(
            owner_org_id=owner_org_id,
            owner_workspace_id=owner_workspace_id,
            ref_org_id=ref_org_id,
            ref_workspace_id=ref_workspace_id,
            ref_is_template=bool(ref_is_template),
        ):
            out_of_scope.append(
                OutOfScopeRef(
                    node_id=node_id,
                    owner_graph_id=owner_graph_id,
                    ref_graph_version_id=ref_graph_version_id,
                    ref_graph_id=ref_graph_id,
                )
            )
    return out_of_scope


def clear_out_of_scope_subgraph_refs(
    node_ids: Sequence[UUID], *, batch_size: int = DEFAULT_BATCH_SIZE
) -> tuple[int, int]:
    """Clear ``ref_graph_version`` and dependent ``ref_port`` links in batches."""
    cleared_nodes = 0
    cleared_ports = 0
    for start in range(0, len(node_ids), batch_size):
        batch = list(node_ids[start : start + batch_size])
        now = timezone.now()
        with transaction.atomic(using="default"):
            cleared_ports += (
                Port.no_workspace_objects.using("default")
                .filter(node_id__in=batch, ref_port__isnull=False)
                .update(ref_port=None, updated_at=now)
            )
            cleared_nodes += (
                Node.no_workspace_objects.using("default")
                .filter(id__in=batch, ref_graph_version__isnull=False)
                .update(ref_graph_version=None, updated_at=now)
            )
    return cleared_nodes, cleared_ports


class Command(BaseCommand):
    help = (
        "Inspect (dry-run default) or clear stored subgraph node references "
        "pointing outside the owning graph's organization/workspace scope."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help=(
                "Clear out-of-scope Node.ref_graph_version and dependent "
                "Port.ref_port links. Defaults to read-only dry-run."
            ),
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help="Maximum number of rows processed per batch (default: 500).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        apply_changes: bool = bool(options["apply"])
        batch_size: int = int(options["batch_size"])
        if batch_size < 1:
            raise CommandError("--batch-size must be a positive integer.")

        refs = find_out_of_scope_subgraph_refs(batch_size=batch_size)
        for ref in refs:
            self.stdout.write(
                f"node_id={ref.node_id} "
                f"owner_graph_id={ref.owner_graph_id} "
                f"ref_graph_version_id={ref.ref_graph_version_id} "
                f"ref_graph_id={ref.ref_graph_id}"
            )

        if not apply_changes:
            self.stdout.write(
                f"Dry run: found {len(refs)} out-of-scope subgraph reference(s). "
                "Re-run with --apply to clear them."
            )
            return

        if not refs:
            self.stdout.write("No out-of-scope subgraph references found.")
            return

        cleared_nodes, cleared_ports = clear_out_of_scope_subgraph_refs(
            [ref.node_id for ref in refs], batch_size=batch_size
        )
        self.stdout.write(
            f"Cleared {cleared_nodes} out-of-scope subgraph reference(s) "
            f"and {cleared_ports} dependent port reference(s)."
        )
