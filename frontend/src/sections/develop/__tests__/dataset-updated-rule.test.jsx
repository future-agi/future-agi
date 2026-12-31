import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, userEvent } from "src/utils/test-utils";
import { datasetListColumns } from "../datasetListColumns";
import { normalizeDatasetRow } from "../hooks/useDatasetsList";

afterEach(cleanup);

const updatedCell = (answer) => {
  const row = normalizeDatasetRow(answer);
  const col = datasetListColumns({ real: true, rowActions: {} }).find(
    (c) => c.id === "updatedAt",
  );
  return render(
    <div>
      {col.cell({ row: { original: row }, getValue: () => row.updated_at })}
    </div>,
  ).container;
};

// The times as get-datasets answers them: Created to the minute and without a
// zone, Updated as the full time.
const CREATED = "2026-12-24 11:00";

describe("Updated column", () => {
  it("claims nothing when no change is recorded: older edits never were", async () => {
    const c = updatedCell({
      created_at: CREATED,
      updated_at: "2026-12-24T11:00:05.123456Z",
    });
    expect(c.textContent).toBe("—");
    await userEvent.hover(screen.getByText("—"));
    expect(
      await screen.findByText("No change recorded since it was created"),
    ).toBeInTheDocument();
  });

  it("shows the time once it differs from Created", () => {
    const c = updatedCell({
      created_at: CREATED,
      updated_at: new Date().toISOString(),
    });
    expect(c.textContent).not.toBe("—");
    expect(c.textContent).toMatch(/now|ago|min/i);
  });
});
