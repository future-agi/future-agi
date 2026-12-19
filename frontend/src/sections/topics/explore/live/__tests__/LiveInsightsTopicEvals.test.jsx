import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import LiveInsights from "../LiveInsights";

// A topic page's "Did your evals notice?" (explore.js t2Card): the answer
// for its one topic ends on the release users stepped down on, and a view
// that can't draw says it is not available for this topic.

const reads = vi.hoisted(() => ({ views: {} }));
vi.mock("../../topic/loop/useLoopSteps", () => ({
  useSimulateReady: () => true,
}));
vi.mock("../liveApi", () => ({
  useLiveRead: (kind, params, enabled = true) => ({
    data: enabled ? reads.views[params.view] : undefined,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { INSTANT_EVAL: "instant_eval" },
  useFeatureDenied: () => false,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const releases = vi.hoisted(() => ({ list: [] }));
vi.mock("src/sections/topics/why/releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useReleaseMarkers: () => releases.list,
}));

const theme = createTheme({ palette: palette("light"), typography });
const scope = {
  project_id: "p1",
  lens: "want",
  measure: "resolution_rate",
  start: "2026-12-07T00:00:00.000Z",
  end: "2026-12-14T00:00:00.000Z",
  filters: [],
  compare: "prev7",
  topic_id: "refund",
};
const measure = {
  id: "resolution_rate",
  unit: "pct",
  higher_is_better: true,
};
const DAYS = Array.from(
  { length: 14 },
  (_, i) => `2026-12-${String(i + 1).padStart(2, "0")}`,
);
// Users fall from 92% to 60% on Dec 8; the eval stays at 89%.
const dropped = DAYS.map((date, i) => ({
  date,
  outcome: i < 7 ? 0.92 : 0.6,
  eval: 0.89,
}));
// Prompt v2.4 lands late on Dec 7, the day before users drop.
const RELEASE = {
  id: "r1",
  name: "Prompt v2.4",
  t: Date.parse("2026-12-07T23:59:00Z"),
};
const envelope = (patch) => ({
  view: "evals",
  lens: "want",
  title: "Evals vs users",
  scope_tag: "What users want · Task completion",
  answer: null,
  state: "ok",
  note: null,
  sorting_note: null,
  items: [],
  extra: {
    eval_id: "e1",
    evals: [{ id: "e1", label: "Task completion", default: true }],
  },
  ...patch,
});
const refund = (chip, series = dropped) => ({
  topic_id: "refund",
  name: "Refund status",
  chip,
  eval_rate: 0.89,
  outcome_rate: 0.61,
  gap: 0.28,
  sessions: 12480,
  series,
});

const setup = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/insights/p1/topics"]}>
          <LiveInsights
            scope={scope}
            measure={measure}
            view="evals"
            onOpen={vi.fn()}
          />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

beforeEach(() => {
  reads.views = {};
  releases.list = [];
});

describe("a topic page's eval answer", () => {
  it("ends on the release users stepped down on when the eval missed it", () => {
    releases.list = [RELEASE];
    reads.views.evals = envelope({
      answer: { text: "Resolved 61% · eval 89%" },
      items: [refund("eval_missed")],
    });
    setup();
    expect(screen.getByText("Did your evals notice?")).toBeVisible();
    expect(
      screen.getByText("Resolved 61% · eval 89% · since Prompt v2.4"),
    ).toBeVisible();
  });

  it("names no release without one, or when the eval tracks users", () => {
    reads.views.evals = envelope({
      answer: { text: "Resolved 61% · eval 89%" },
      items: [refund("eval_missed")],
    });
    const { unmount } = setup();
    expect(screen.getByText("Resolved 61% · eval 89%")).toBeVisible();
    unmount();

    releases.list = [RELEASE];
    reads.views.evals = envelope({
      answer: { text: "No gap · eval tracks outcomes" },
      items: [refund(null)],
    });
    setup();
    expect(screen.getByText("No gap · eval tracks outcomes")).toBeVisible();
  });

  it("says a view that can't draw is not available for this topic", () => {
    reads.views.evals = envelope({ state: "cannot_draw" });
    setup();
    expect(
      screen.getByText("This view is not available for this topic."),
    ).toBeVisible();
  });
});
