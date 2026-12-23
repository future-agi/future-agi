// EditDatasetBehaviorView.put (futureagi/model_hub/views/develop_dataset.py)
// keeps only is_visible and is_frozen of a column, so no role can be set.
import { describe, expect, it, vi } from "vitest";
import { columnActionMenuItems } from "../common";
import { dataHelpText } from "../DataGrid/dataHelp";

const names = (column) =>
  columnActionMenuItems(column, false, {
    queryClient: { setQueriesData: vi.fn(), setQueryData: vi.fn() },
    datasetId: "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11",
  }).map((item) => item?.name);

describe("column menu of a data column", () => {
  it("offers no Set role and keeps the other actions", () => {
    const items = names({
      id: "6d1b1f7e-3c55-4a2b-8e4b-1f6a9c2d7e01",
      name: "expected_reply",
      originType: "OTHERS",
      dataType: "text",
      role: null,
    });
    expect(items).not.toContain("Set role");
    expect(items).toEqual(
      expect.arrayContaining([
        "Edit Column Name",
        "Edit Column Type",
        "Delete Column",
      ]),
    );
  });
});

describe("grid footer", () => {
  it("does not ask to mark a column's role", () => {
    const help = dataHelpText({
      kind: "rows",
      total: 3,
      columns: [{ id: "c1", name: "question", role: null }],
    });
    expect(help.each).toBe("");
    expect(help.lead).toBe("3 rows.");
  });
});
