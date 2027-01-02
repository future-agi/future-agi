import React from "react";
import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("src/api/develop/dataset-splits", () => ({
  useDatasetSplits: () => ({ data: [] }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ deletedRowIds: [], pendingStatus: {} }),
  ROW_STATUS_LABEL: { needs_review: "Needs review" },
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import { RowNumberCell } from "../SystemCells";
import { rowKindOf } from "src/sections/develop-detail/TaskSuite/itemModel";
import { productionOfSelection } from "../../Versions/retestEvals";
import { restorableRows } from "../../Versions/versionText";

it("shows saved status and kind and supplies the production re-test criterion", () => {
  const metadata = {
    status: "needs_review",
    status_reason: "Confirm the expected reply",
    kind: "conversation",
    production: {
      outcome: "fail",
      criterion: "Resolution",
      template_id: "judge",
      reason: "No callback",
      failing_turn: 2,
    },
  };
  const row = {
    row_id: "saved-row",
    version_item_id: "saved-item",
    order: 0,
    row_meta: { ...metadata, metadata },
  };
  render(<RowNumberCell data={row} context={{ datasetId: "dataset" }} />);
  expect(screen.getByTestId("row-status-needs_review")).toHaveAttribute(
    "aria-label",
    "Needs review: Confirm the expected reply",
  );
  expect(screen.getByTestId("row-kind-badge")).toHaveAttribute(
    "aria-label",
    "Conversation",
  );
  expect(rowKindOf(row, "rows")).toBe("conversation");
  expect(productionOfSelection({ rowIds: [row.row_id], rows: [row] })).toEqual({
    count: 1,
    criterion: "Resolution",
    template_id: "judge",
  });
});

it("excludes a selected row restored in the third version from restore actions", () => {
  const restored = {
    row_id: "restored",
    order: 0,
    row_meta: {
      change: { kind: "deleted", version: 2, in_latest: true, restored_in: 3 },
    },
  };
  const missing = {
    row_id: "missing",
    order: 1,
    row_meta: { change: { kind: "deleted", version: 2 } },
  };
  expect(restorableRows([restored, missing], 2)).toEqual({
    rows: [{ row_id: "missing", n: 2 }],
    from: 1,
  });
  expect(restorableRows([restored], 2)).toBeNull();
});
