import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { skeleton } from "src/theme/overrides/components/skeleton";
import DatasetListSkeleton from "../DatasetListSkeleton";

afterEach(cleanup);

describe("loading skeleton", () => {
  it("rail placeholder rows match the real folder rail rows: 30 px tall, nested rows indented", () => {
    render(<DatasetListSkeleton rail bars={3} />);
    const rows = within(
      screen.getByTestId("folder-rail-skeleton"),
    ).getAllByTestId("folder-rail-skeleton-row");
    expect(rows.length).toBeGreaterThanOrEqual(4);
    rows.forEach((row) => expect(row).toHaveStyle({ minHeight: "30px" }));
    const pl = (row) => Number.parseFloat(getComputedStyle(row).paddingLeft);
    expect(pl(rows[0])).toBe(8);
    expect(pl(rows.at(-1))).toBeGreaterThan(pl(rows[0]));
  });
});

describe("loading line", () => {
  it("says what is loading in words, beside the placeholder rows", () => {
    render(<DatasetListSkeleton rail bars={3} />);
    const line = screen.getByRole("status");
    expect(line.textContent).toBe("Loading datasets\u2026");
  });

  it("keeps the rail's placeholders as text bars, not circles", () => {
    render(<DatasetListSkeleton rail bars={3} />);
    const rows = screen.getAllByTestId("folder-rail-skeleton-row");
    rows.forEach((row) =>
      expect(row.querySelector(".MuiSkeleton-circular")).toBeNull(),
    );
  });
});

describe("phone loading skeleton", () => {
  it("says Loading datasets… on a phone too", () => {
    render(<DatasetListSkeleton phone rail bars={3} />);
    expect(screen.getByRole("status").textContent).toBe(
      "Loading datasets\u2026",
    );
  });

  it("holds the All / Starred / No folder block at the loaded height so the page does not jump", () => {
    render(<DatasetListSkeleton phone rail bars={3} />);
    const block = screen.getByTestId("folder-chips-skeleton");
    const rows = within(block).getAllByTestId("folder-rail-skeleton-row");
    expect(rows).toHaveLength(3);
    rows.forEach((row) => expect(row).toHaveStyle({ minHeight: "30px" }));
    expect(screen.getAllByTestId("card-skeleton").length).toBeGreaterThan(0);
  });

  it("has no folder block when the list has no folders to load", () => {
    render(<DatasetListSkeleton phone bars={3} />);
    expect(screen.queryByTestId("folder-chips-skeleton")).toBeNull();
  });
});

describe("skeleton tone", () => {
  const root = (mode) =>
    skeleton(createTheme({ palette: palette(mode) })).MuiSkeleton.styleOverrides
      .root.backgroundColor;

  it("uses the divider token: unchanged in light, a quiet step in dark", () => {
    expect(root("light")).toBe("#E4E4E7");
    expect(root("dark")).toBe("#232326");
  });
});
