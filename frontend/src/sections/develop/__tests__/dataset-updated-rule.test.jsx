import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import { datasetListColumns } from "../datasetListColumns";

afterEach(cleanup);

const updatedCell = (row) => {
  const col = datasetListColumns({ real: true, rowActions: {} }).find(
    (c) => c.id === "updatedAt",
  );
  return render(
    <div>
      {col.cell({ row: { original: row }, getValue: () => row.updated_at })}
    </div>,
  ).container;
};

describe("Updated column", () => {
  const now = new Date().toISOString();
  it("says Not changed when the dataset was never changed after it was created", () => {
    const c = updatedCell({ createdAt: now, updated_at: now });
    expect(c.textContent).toBe("Not changed");
  });

  it("shows the time once it differs from Created", () => {
    const old = new Date(Date.now() - 3 * 3600_000).toISOString();
    const c = updatedCell({ createdAt: old, updated_at: now });
    expect(c.textContent).not.toBe("Not changed");
    expect(c.textContent).toMatch(/now|ago|min/i);
  });
});
