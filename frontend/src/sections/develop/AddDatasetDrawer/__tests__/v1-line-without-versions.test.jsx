import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import V1PreviewLine from "../V1PreviewLine";
import { v1LineText } from "../v1Line";

const gate = vi.hoisted(() => ({ versions: false }));
// Unit tests count as a world with versions; the shipped page is not one.
vi.mock("src/sections/develop-detail/DataTab/dataAccessGate", async (real) => ({
  ...(await real()),
  versionedGridWritesOn: () => gate.versions,
}));

// As the imports preview answers for a copy (services/dataset_imports.py).
const COPY = {
  name: "Copy of cases",
  rows: 4,
  columns: 3,
  note: "Imported from a dataset",
};
const SPEC = {
  number_of_rows: 3,
  columns: [{ name: "question", type: "text", role: "input" }],
};

afterEach(() => {
  cleanup();
  gate.versions = false;
});

describe("the last line of the new dataset windows", () => {
  it("promises no version where edits are saved at once", () => {
    expect(v1LineText(COPY)).toBe(
      'Creates "Copy of cases" · 4 rows · 3 columns',
    );
    render(<V1PreviewLine name="Blank" spec={SPEC} />);
    expect(screen.getByTestId("v1-preview").textContent).toBe(
      'Creates "Blank" · 3 rows · 1 column · roles: input',
    );
  });

  it("names v1 again once a save makes versions", () => {
    gate.versions = true;
    expect(v1LineText(COPY)).toBe(
      'Creates "Copy of cases" at v1 · 4 rows · 3 columns · note: Imported from a dataset',
    );
    render(<V1PreviewLine name="Blank" spec={SPEC} />);
    expect(screen.getByTestId("v1-preview").textContent).toMatch(
      /your first save is v1$/,
    );
  });

  it("says nothing before the preview has answered", () => {
    expect(v1LineText(null)).toBe("");
  });
});
