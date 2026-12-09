import React from "react";
import { expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import SpanGrid from "../SpanGrid";

const { mockGrid } = vi.hoisted(() => ({ mockGrid: vi.fn(() => null) }));

vi.mock("ag-grid-react", async (importOriginal) => {
  const { forwardRef } = await import("react");
  return {
    ...(await importOriginal()),
    AgGridReact: forwardRef((props, ref) => mockGrid(props, ref)),
  };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("../LLMTracingSpanDetailDrawer", () => ({ default: () => null }));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

it("reserves room for a 24-character span eval heading beside the pinned name", () => {
  const name = "walk28-judge-mwzpv68j-xy";
  render(
    <SpanGrid
      ref={React.createRef()}
      filters={[]}
      hideDetailDrawer
      columns={[
        { id: "span_name", name: "Name", isVisible: true },
        {
          id: "mock-judge-1",
          name,
          groupBy: "Evaluation Metrics",
          outputType: "Pass/Fail",
          targetType: "span",
          isVisible: true,
        },
      ]}
    />,
  );

  const { columnDefs } = mockGrid.mock.lastCall[0];
  const nameColumn = columnDefs.find((column) => column.field === "span_name");
  const evalColumn = columnDefs.find(
    (column) => column.groupId === "Evaluation Metrics",
  ).children[0];

  expect(nameColumn.minWidth).toBe(280);
  expect(evalColumn.headerName).toBe(name);
  // Chromium left 132px of a 200px column for text. Budget the remaining
  // 68px for chrome and 8px per character (146px / 21 chars observed).
  expect(evalColumn.minWidth).toBeGreaterThanOrEqual(68 + name.length * 8);
});
