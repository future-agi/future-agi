import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import DataTable from "../DataTable";

// Regression test for record-id selection contract:
// Selecting row 0 with a digit-led UUID (e.g. "3fa85f64-...") must emit that
// exact UUID as the key (never index 0 and never parsed via parseInt to row 3).
describe("DataTable digit-led UUID selection & caller contract", () => {
  const ROWS = [
    { id: "3fa85f64-5717-4562-b3fc-2c963f66afa6", name: "Row 0 (digit-led UUID)" },
    { id: "a1b2c3d4-0000-4000-8000-000000000001", name: "Row 1" },
    { id: "b2c3d4e5-0000-4000-8000-000000000002", name: "Row 2" },
    { id: "c3d4e5f6-0000-4000-8000-000000000003", name: "Row 3 (must not be hit)" },
  ];

  const COLUMNS = [
    { id: "name", accessorKey: "name", header: "Name", size: 220 },
  ];

  it("submits row 0's digit-led UUID directly instead of a positional index", () => {
    const onRowSelectionChange = vi.fn();
    render(
      <DataTable
        columns={COLUMNS}
        data={ROWS}
        rowCount={ROWS.length}
        getRowId={(r) => r.id}
        enableSelection
        rowSelection={{}}
        onRowSelectionChange={onRowSelectionChange}
      />,
    );

    const checkboxes = screen.getAllByRole("checkbox");
    // Index 0 is the header select-all checkbox; index 1 is row 0.
    fireEvent.click(checkboxes[1]);

    const lastCall = onRowSelectionChange.mock.calls.at(-1);
    expect(lastCall).toBeTruthy();
    const [selectionMap, selectedRecords] = lastCall;
    expect(selectionMap).toEqual({
      "3fa85f64-5717-4562-b3fc-2c963f66afa6": true,
    });
    expect(selectedRecords.map((r) => r.id)).toEqual([
      "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    ]);
    // Resolving by record id (as all callers must) yields row 0, never row 3.
    const resolved = ROWS.filter((item) => Boolean(selectionMap[item.id]));
    expect(resolved.map((r) => r.id)).toEqual([
      "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    ]);
  });

  it("ensures bulk-action DataTable callers resolve selection by record id, never parseInt", () => {
    const currentDir = path.dirname(fileURLToPath(import.meta.url));
    const srcRoot = path.resolve(currentDir, "../../..");
    const callers = [
      "sections/evals/components/EvalsListView.jsx",
      "sections/develop/DevelopView.jsx",
      "sections/develop-detail/ExperimentTab/ExperimentTab.jsx",
      "sections/projects/Alerts/components/AlertsListView/AlertsListView.jsx",
      "sections/knowledge-base/KnowledgeBaseData/KnowledgeBaseData.jsx",
      "sections/agent-playground/connected/ConnectedAgentsView.jsx",
      "sections/common/EvalsTasks/TaskListView.jsx",
      "sections/agent-playground/AgentListView/AgentListView.jsx",
      "sections/persona/PersonaListView.jsx",
      "sections/project/ExperimentListView.jsx",
      "sections/project/ObserveListView.jsx",
      "sections/test/TestRuns/TestRunsGrid.jsx",
    ];

    for (const rel of callers) {
      const code = fs.readFileSync(path.join(srcRoot, rel), "utf8");
      expect(code, `${rel} must not index rows via parseInt`).not.toMatch(
        /(?:items|rows)\[\s*parseInt\(/,
      );
      expect(code, `${rel} must not index selection by row position`).not.toMatch(
        /selection\[\s*index\s*\]/,
      );
    }
  });
});
