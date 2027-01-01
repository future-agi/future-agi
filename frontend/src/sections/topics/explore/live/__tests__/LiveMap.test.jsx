import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveMap from "../LiveMap";

const reads = vi.hoisted(() => ({
  meta: null,
  refetch: vi.fn(),
  loading: false,
  failed: false,
  total: 0,
}));
vi.mock("../liveApi", () => ({
  useLiveRead: () => ({
    data: { meta: reads.meta, points: [], clusters: [] },
    isLoading: reads.loading,
    isError: reads.failed,
    refetch: reads.refetch,
  }),
}));
vi.mock("../../ConversationMap", () => ({ MapView: () => null }));
vi.mock("../../conversationLayout", () => ({
  semanticCloud: () => ({ total: reads.total, groups: [] }),
}));

const theme = createTheme({ palette: palette("light"), typography });
const scope = {
  project_id: "p1",
  lens: "want",
  end: "2026-12-14T00:00:00.000Z",
  filters: [],
};
const setup = (onBack, extra = {}) =>
  render(
    <ThemeProvider theme={theme}>
      <LiveMap
        scope={scope}
        days="7"
        onOpen={vi.fn()}
        onReview={vi.fn()}
        onExample={vi.fn()}
        onBack={onBack}
        {...extra}
      />
    </ThemeProvider>,
  );

beforeEach(() => {
  reads.meta = null;
  reads.loading = false;
  reads.failed = false;
  reads.total = 0;
  reads.refetch.mockReset();
});

describe("the map's loading, sorting and error states", () => {
  it("says the map appears when its data loads", () => {
    reads.loading = true;
    setup(vi.fn());
    expect(
      screen.getByText("Map appears when the map data loads"),
    ).toBeVisible();
  });

  it("says how far the grouping has got with sorting", () => {
    reads.meta = { state: "sorting", sorting_pct: 0.41 };
    setup(vi.fn());
    expect(
      screen.getByText("Map appears when this grouping finishes sorting · 41%"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeVisible();
  });

  it("says the map could not be drawn, with Refresh", () => {
    reads.failed = true;
    setup(vi.fn());
    expect(screen.getByText("The map could not be drawn.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(reads.refetch).toHaveBeenCalled();
  });
});

describe("the map of what the AI did", () => {
  it("names the grouping the page's other views stay on", () => {
    reads.total = 1;
    reads.meta = { state: "ok", total: 1, caption: "The server's own line" };
    setup(vi.fn(), { lens: "did", others: "Where AI falls short" });
    expect(
      screen.getByText(
        "What the AI did is on the map only. The other views stay on Where AI falls short.",
      ),
    ).toBeVisible();
    expect(screen.queryByText("The server's own line")).toBeNull();
  });
});

describe("Map with nothing to draw", () => {
  it("says why there is no map, with a way back and no Refresh", () => {
    reads.meta = { state: "no_layout", layout_queued: false };
    const onBack = vi.fn();
    setup(onBack);
    expect(
      screen.getByText(/The map is drawn from conversation embeddings/),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Back to topics" }));
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("names missing embeddings when the server says so", () => {
    reads.meta = {
      state: "no_layout",
      layout_queued: false,
      reason: "no_vectors",
    };
    setup(vi.fn());
    expect(
      screen.getByText(
        "No embeddings for these sessions, so the map can't be drawn.",
      ),
    ).toBeVisible();
  });

  it("keeps Refresh while a layout is being prepared", () => {
    reads.meta = { state: "no_layout", layout_queued: true };
    setup(vi.fn());
    expect(screen.getByText("Preparing the conversation map…")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(reads.refetch).toHaveBeenCalled();
  });

  it("offers no way back when the page gives none", () => {
    reads.meta = { state: "no_layout", layout_queued: false };
    setup(undefined);
    const back = { name: "Back to topics" };
    expect(screen.queryByRole("button", back)).toBeNull();
  });
});
