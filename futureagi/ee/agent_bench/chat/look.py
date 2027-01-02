"""Reads the truth out of the databases, with SQL and the ORM. Nothing here goes
through a tool of Falcon, and nothing is taken from the generator's memory."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any, cast

from ee.agent_bench.chat.world import World


class Look:
    """Questions to the stored world."""

    def __init__(self, world: World):
        from ee.agent_bench.chat.store import clickhouse

        self.world = world
        self.known = world.known
        self._client = clickhouse()

    def close(self) -> None:
        self._client.close()

    # ── Traffic, in ClickHouse ──

    def _where(self, project: Any, day: date | None, end: date | None) -> str:
        where = f"project_id = '{project.id}' AND is_deleted = 0"
        if day:
            after = (end or day) + timedelta(days=1)
            where += f" AND start_time >= '{day}' AND start_time < '{after}'"
        return where

    def spans(
        self,
        select: str,
        project: Any,
        *more: str,
        day: date | None = None,
        end: date | None = None,
        rest: str = "",
    ) -> list[tuple[Any, ...]]:
        where = " AND ".join([self._where(project, day, end), *more])
        rows: list[tuple[Any, ...]] = self._client.query(
            f"SELECT {select} FROM spans FINAL WHERE {where} {rest}"
        ).result_rows
        return rows

    def traces(self, project: Any, *more: str, **when: Any) -> int:
        """A trace is its root span: its status is that of the trace."""
        found = self.spans("count()", project, "parent_span_id = ''", *more, **when)
        count: int = found[0][0]
        return count

    def failed(self, project: Any, *more: str, **when: Any) -> int:
        return self.traces(project, "status = 'ERROR'", *more, **when)

    # ── Records, in Postgres ──

    def table(self, dataset: Any) -> list[dict[str, str | None]]:
        """The rows of a dataset as people see them."""
        from model_hub.models.develop_dataset import Cell

        rows: dict[int, dict[str, str | None]] = {}
        cells = Cell._base_manager.filter(row__dataset_id=dataset.id, deleted=False)
        for order, name, value in cells.values_list(
            "row__order", "column__name", "value"
        ):
            rows.setdefault(order, {})[name] = value
        return [rows[order] for order in sorted(rows)]

    def rows(self, dataset: Any) -> int:
        from model_hub.models.develop_dataset import Row

        return Row._base_manager.filter(dataset_id=dataset.id, deleted=False).count()

    def datasets(self, workspace: Any = None) -> list[Any]:
        from model_hub.models.develop_dataset import Dataset

        workspace = workspace or self.known["workspace"]
        return list(
            Dataset._base_manager.filter(
                workspace_id=workspace.id, deleted=False
            ).order_by("name")
        )

    def projects(self) -> list[Any]:
        from tracer.models.project import Project

        return list(
            Project._base_manager.filter(
                workspace_id=self.known["workspace"].id, deleted=False
            ).order_by("name")
        )

    def people(self) -> list[tuple[str, str, str]]:
        """(name, address, role) of everybody in the organization."""
        from accounts.models.organization_membership import OrganizationMembership

        rows = OrganizationMembership._base_manager.filter(
            organization_id=self.known["organization"].id, is_active=True, deleted=False
        )
        return list(
            rows.order_by("user__email").values_list(
                "user__name", "user__email", "role"
            )
        )

    def versions(self, prompt: Any) -> list[tuple[int, str, bool]]:
        """(number, change, whether it is live), oldest first."""
        from model_hub.models.run_prompt import PromptVersion

        rows = PromptVersion._base_manager.filter(
            original_template_id=prompt.id, deleted=False
        )
        return sorted(
            # The column may be empty, but every version of a world has a message.
            (int(version[1:]), cast(str, change), live)
            for version, change, live in rows.values_list(
                "template_version", "commit_message", "is_default"
            )
        )

    def live(self, prompt: Any) -> int:
        return next(number for number, _, live in self.versions(prompt) if live)

    def items(self, queue: Any) -> list[tuple[str, str | None]]:
        """(status, name of the person) of every item."""
        from model_hub.models.annotation_queues import QueueItem

        return list(
            QueueItem._base_manager.filter(queue_id=queue.id, deleted=False)
            .order_by("id")
            .values_list("status", "assigned_to__name")
        )

    def issues(self, *projects: Any, **match: Any) -> list[Any]:
        from tracer.models.trace_error_analysis import TraceErrorGroup

        ids = [p.id for p in projects] or [p.id for p in self.projects()]
        return list(
            TraceErrorGroup._base_manager.filter(
                project_id__in=ids, deleted=False, **match
            )
            .select_related("assignee", "project")
            .order_by("cluster_id")
        )

    def runs(self, agent: Any) -> list[Any]:
        """Newest first."""
        from simulate.models.test_execution import TestExecution

        return list(
            TestExecution._base_manager.filter(
                agent_definition_id=agent.id, deleted=False
            ).order_by("-started_at")
        )

    def failed_calls(self, run: Any) -> int:
        from simulate.models.test_execution import CallExecution

        return CallExecution._base_manager.filter(
            test_execution_id=run.id, deleted=False, status="failed"
        ).count()

    def fresh(self, row: Any) -> Any:
        return type(row)._base_manager.get(pk=row.pk)


def count_by(values: Any) -> Counter[Any]:
    return Counter(values)
