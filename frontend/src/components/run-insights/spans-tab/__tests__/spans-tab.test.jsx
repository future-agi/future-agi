import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";

// Span-list rows hold one bare value per annotation label, so the run
// insights Spans tab must build its annotation columns in the span-list
// layout: one column per label reading that value, never per-annotator
// columns that could only be empty.

const { gridState } = vi.hoisted(() => ({ gridState: { props: null } }));

vi.mock("src/components/ag-grid/AgGridReact", async () => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(
    function MockAgGridReact(props, _ref) {
      gridState.props = props;
      return null;
    },
  );
  return { AgGridReact };
});
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ projectId: "project-1", runId: "run-1" }),
}));
vi.mock("src/utils/axios", () => ({
  readQuery: vi.fn(),
  default: { get: vi.fn() },
  endpoints: { project: { getSpanList: () => "/spans/" } },
}));
vi.mock("src/components/filter", () => ({
  ComplexFilterPanel: () => null,
  inventoryToCatalogProps: () => ({}),
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({
    attributes: [],
    inventoryControlProps: {},
  }),
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);
vi.mock("src/utils/Mixpanel", () => ({
  Events: { filterApplied: "filter" },
  trackEvent: vi.fn(),
}));

import SpanTab from "../spans-tab";

const TEXT_LABEL = {
  id: "label-text",
  name: "Reviewer note",
  groupBy: "Annotation Metrics",
  annotationLabelType: "text",
  settings: {},
  annotators: { "user-1": { user_id: "user-1", user_name: "Kartik" } },
};

describe("run insights Spans tab annotation columns", () => {
  it("shows a text label as one column reading the span value", () => {
    render(
      <SpanTab
        columns={[TEXT_LABEL]}
        setColumns={vi.fn()}
        setTraceDetailDrawerOpen={vi.fn()}
        filterOpen={false}
        setFilterOpen={vi.fn()}
        setIsFilterApplied={vi.fn()}
      />,
    );

    const textColumns = gridState.props.columnDefs.filter(
      (col) => col.headerComponentParams?.metricId === "label-text",
    );
    expect(textColumns).toHaveLength(1);
    expect(textColumns[0].field).toBe("label-text");
    expect(
      textColumns[0].valueGetter({ data: { "label-text": "looks good" } }),
    ).toBe("looks good");
  });
});
