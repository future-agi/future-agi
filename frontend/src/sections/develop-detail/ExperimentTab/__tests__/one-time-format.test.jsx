// The Updated column and the footer say time the same way: from one helper,
// no seconds, whole minutes past 60 s.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { UpdatedCell } from "../R4Cells";
import LivePill from "../LivePill";

vi.mock("../RunStatusCell", () => ({ default: () => null }));

afterEach(cleanup);

// Anchor the fake clock to the real one: RelativeTime's shared page clock is
// read once at import (real time) and both cells and the footer take the later
// of it and Date.now(), so a fixed past date would read as hours ago once the
// wall clock passes it.
const NOW = Date.now();
const run = (secs) => ({
  run_id: "r",
  status: "Completed",
  completed_at: new Date(NOW - secs * 1000).toISOString(),
});
const cell = (secs) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <UpdatedCell node={{}} data={run(secs)} context={{}} />
      </MemoryRouter>
    </ThemeProvider>,
  );

describe("Updated column time", () => {
  it("says just now for 12 s and for 13 s alike", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      cell(12);
      expect(screen.getByText("just now")).toBeTruthy();
      cleanup();
      cell(13);
      expect(screen.getByText("just now")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("goes by whole minutes from 60 s", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      cell(130);
      expect(screen.getByText("2m ago")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("footer time", () => {
  it("says Refreshed just now at 15 s, not 15s ago", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      render(
        <ThemeProvider theme={createTheme()}>
          <LivePill variant="inline" updatedAt={NOW - 15_000} polling={false} />
        </ThemeProvider>,
      );
      expect(screen.getByTestId("live-pill")).toHaveTextContent(
        "Refreshed just now",
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("says whole minutes past 60 s", () => {
    vi.useFakeTimers({ now: NOW });
    try {
      render(
        <ThemeProvider theme={createTheme()}>
          <LivePill
            variant="inline"
            updatedAt={NOW - 150_000}
            polling={false}
          />
        </ThemeProvider>,
      );
      expect(screen.getByTestId("live-pill")).toHaveTextContent(
        "Refreshed 2m ago",
      );
    } finally {
      vi.useRealTimers();
    }
  });
});
