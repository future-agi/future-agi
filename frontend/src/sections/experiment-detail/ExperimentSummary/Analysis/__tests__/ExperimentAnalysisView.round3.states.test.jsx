// Compare Summary, round 3: the error card is a centred empty state with its
// cause and request id; the loading state says so and stays visible in dark.
import React from "react";
import { createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import {
  analysisRead,
  hooks,
  httpFailure,
  idleStats,
  renderSummary,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary error card", () => {
  it("is a centred empty state with an icon, the cause and Retry", () => {
    const refetch = vi.fn();
    state(
      { isError: true, error: httpFailure(503, "Temporarily down.") },
      refetch,
    );
    renderSummary();
    const card = screen.getByRole("alert");
    expect(within(card).getByTestId("summary-error-icon")).toBeInTheDocument();
    expect(within(card).getByText("Temporarily unavailable")).toBeVisible();
    expect(within(card).getByText(/Retry in a moment/)).toBeVisible();
    expect(getComputedStyle(card).textAlign).toBe("center");
    expect(getComputedStyle(card).alignItems).toBe("center");
    fireEvent.click(within(card).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("puts the icon in the shared rounded-square error tile, not a bare circle", () => {
    state({ isError: true, error: httpFailure(503, "Temporarily down.") });
    renderSummary();
    const tile = screen.getByTestId("summary-error-icon").parentElement;
    const style = getComputedStyle(tile);
    expect(style.width).toBe("40px");
    expect(style.height).toBe("40px");
    expect(style.borderRadius).not.toBe("50%");
    expect(style.backgroundColor).not.toBe("");
  });

  it("does not leave a tall empty block under the actions", () => {
    state({ isError: true, error: httpFailure(503, "Temporarily down.") });
    renderSummary();
    const card = screen.getByRole("alert");
    const padding = Number.parseFloat(getComputedStyle(card).paddingBottom);
    expect(padding).toBeLessThanOrEqual(24);
  });

  it("shows the status and the request id the API returned", () => {
    state({
      isError: true,
      error: httpFailure(500, "boom", { requestId: "req-7f3a9c" }),
    });
    renderSummary();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Error 500 · Request ID req-7f3a9c",
    );
  });

  it("shows the status alone when the API returned no request id", () => {
    state({ isError: true, error: httpFailure(503, "down") });
    renderSummary();
    const card = screen.getByRole("alert");
    expect(card).toHaveTextContent("Error 503");
    expect(card).not.toHaveTextContent(/request id/i);
  });
});

describe("compare Summary loading", () => {
  it("says it is loading in words you can see", () => {
    state({ isLoading: true });
    renderSummary();
    expect(screen.getByText("Loading the summary…")).toBeVisible();
  });

  it("draws the skeletons brighter in the dark theme", () => {
    const alphaOf = (el) =>
      Number(
        /rgba?\([^)]*?,\s*([\d.]+)\)$/.exec(
          getComputedStyle(el).backgroundColor,
        )?.[1] ?? 1,
      );
    state({ isLoading: true });
    renderSummary({}, { theme: createTheme({ palette: palette("dark") }) });
    const skeleton = screen
      .getByTestId("runs-skeleton")
      .querySelector(".MuiSkeleton-root");
    expect(alphaOf(skeleton)).toBeGreaterThanOrEqual(0.18);
  });

  it("keeps the ready page free of the error card", () => {
    state({ data: analysisRead({ metrics: [] }) });
    renderSummary();
    expect(screen.queryByTestId("summary-error-icon")).toBeNull();
  });
});
