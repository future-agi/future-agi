import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { UpdatedCell } from "../R4Cells";

vi.mock("../RunStatusCell", () => ({ default: () => null }));
afterEach(cleanup);

// Anchored to the real clock at load: RelativeTime reads max(shared tick,
// Date.now()), and its shared tick starts at the real import time, so a
// fixed date in the past would read hours late once the wall clock passes it.
const NOW = Date.now();
const leaf = (secs, extra = {}) => ({
  data: {
    run_id: `r${secs}`,
    status: "Completed",
    completed_at: new Date(NOW - secs * 1000).toISOString(),
    ...extra,
  },
});
const group = (leaves) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <UpdatedCell
          node={{ group: true, allLeafChildren: leaves }}
          data={undefined}
          context={{}}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );

describe("the group row's Updated cell", () => {
  it("says Latest and the newest update among its runs", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      group([leaf(7200), leaf(130), leaf(86400)]);
      const cell = screen.getByTestId("group-updated");
      expect(cell).toHaveTextContent("Latest");
      expect(cell).toHaveTextContent("2m ago");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows a dash that explains itself when no run has a time", () => {
    group([{ data: { run_id: "a" } }]);
    const cell = screen.getByTestId("group-updated");
    expect(cell).toHaveTextContent("—");
    expect(cell).toHaveAttribute(
      "aria-label",
      expect.stringMatching(/no run/i),
    );
  });
});
