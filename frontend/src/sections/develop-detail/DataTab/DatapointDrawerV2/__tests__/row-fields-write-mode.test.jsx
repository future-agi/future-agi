// A hosted build claims dataset versions, but its Row view still writes each
// field at once through update_cell_value/ (dataAccessGate). The Row tab says
// so, and offers no row-metadata pencil: that write route takes one column's
// value (UpdateCellValueView in model_hub/views/develop_dataset.py).
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import FieldEditor from "../FieldEditor";
import RowFieldsTab from "../RowFieldsTab";

vi.mock("../OutputCard", () => ({ default: () => null }));
vi.mock("../RowFieldsStrip", () => ({ default: () => null }));
vi.mock("../RowSectionBar", () => ({ default: () => null }));
vi.mock("../rowSummary", () => ({ rowSummaryParts: () => [] }));
vi.mock("src/sections/common/Collab/FieldCollabMenu", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Collab/FieldTranslation", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: undefined }),
}));
vi.mock("src/sections/common/ux/oneview/useOutline", () => ({
  default: () => ({
    isOpen: () => true,
    toggle: () => {},
    allOpen: true,
    collapseAll: () => {},
    expandAll: () => {},
  }),
}));
// The capability says versioned (dataset.versions claimed and shown), as in
// a hosted build.
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => false,
}));

afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
});

const MODEL = {
  input: [
    {
      column: { id: "c1", name: "question", data_type: "text" },
      value: "Why?",
    },
  ],
  expected: [],
  outputs: [],
  evals: [],
  human: [],
  metadata: [],
  noRole: [],
  rowMetadata: { value: { tier: "gold" }, edited: false },
};

const showRowTab = (classic) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
        <RowFieldsTab
          model={MODEL}
          row={{ row_id: "R", c1: { cell_value: "Why?" } }}
          view={{ mode: "formatted", diffOn: false, asOf: null }}
          edit={{
            classic,
            canEdit: true,
            editingId: null,
            start: () => {},
            revert: () => {},
            apply: () => {},
            metaKey: "__row_metadata__",
          }}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const pencil = () =>
  screen.queryByRole("button", { name: "Edit Other metadata" });

describe("Row tab write mode", () => {
  it("offers no row metadata pencil while the Row view writes at once", () => {
    showRowTab(true);
    expect(screen.getByText("Other metadata")).toBeTruthy();
    expect(pencil()).toBeNull();
  });

  it("keeps the pencil where edits are staged", () => {
    showRowTab(false);
    expect(pencil()).not.toBeNull();
  });

  it("says a hosted edit is saved when applied, not with a version", () => {
    vi.stubEnv("MODE", "production");
    render(
      <FieldEditor
        dataType="text"
        value="Why?"
        onApply={() => {}}
        onCancel={() => {}}
      />,
    );
    expect(screen.getByText("Saved when you apply.")).toBeTruthy();
    expect(screen.queryByText("Saved with the next version.")).toBeNull();
  });
});
