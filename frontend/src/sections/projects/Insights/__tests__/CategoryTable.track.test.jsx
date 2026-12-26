/* eslint-disable react/prop-types */
import React, { useMemo } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";

const state = vi.hoisted(() => ({
  topics: true,
  mode: "live",
  tracked: [],
  trackedReads: [],
}));
const track = vi.hoisted(() => ({ mutateAsync: vi.fn() }));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/sections/topics/topicsTabFlag", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicsTabEnabled: () => state.topics,
}));
vi.mock("src/sections/topics/explore/api/configApi", () => ({
  useTopicsMode: () => state.mode,
  useTopicsConfig: () => ({
    data: {
      status: state.mode,
      unit_label: { one: "session", many: "sessions" },
      lenses: [
        { id: "want", name: "What users want", enabled: true },
        { id: "short", name: "Where AI falls short", enabled: true },
      ],
    },
  }),
}));
vi.mock("src/sections/topics/explore/api/topicsKeys", () => ({
  invalidateTopics: vi.fn(),
}));
vi.mock("src/sections/topics/explore/api/trackApi", () => ({
  useTrackTopic: () => track,
  useTrackedCategories: (pid, configId, { enabled }) => {
    state.trackedReads.push({ pid, configId, enabled });
    return { data: enabled ? state.tracked : undefined };
  },
  trackKeys: {
    tracked: (pid, cid) => ["topics", "track", "tracked", pid, cid],
    matched: (pid, cid) => ["topics", "track", "matched", pid, cid],
  },
}));

import CategoryTable from "../CategoryTable";
import { ReportProvider, useReportModel } from "../reportContext";

const theme = createTheme({ palette: palette("light") });
const CONFIG = { id: "cfg-1", lens: "failures", categories: [] };
const RUN = {
  id: "run-1",
  config_id: "cfg-1",
  unit: "sessions",
  status: "completed",
  result: {
    totals: { count: 30 },
    categories: [
      {
        id: "c1",
        name: "Refunds",
        level: 1,
        description: "Users asking for their money back.",
        stats: { count: 20, share: 0.67 },
      },
      {
        id: "c2",
        name: "Order status",
        level: 1,
        stats: { count: 10, share: 0.33 },
      },
    ],
  },
};

function Report({ openCategory, run, reportLens }) {
  const model = useReportModel(CONFIG, run);
  const context = useMemo(
    () => ({
      ...model,
      projectId: "p1",
      runId: run.id,
      unit: run.unit,
      openCategory,
      openExample: () => {},
    }),
    [model, run, openCategory],
  );
  return (
    <ReportProvider value={context}>
      <CategoryTable reportId="cfg-1" run={run} reportLens={reportLens} />
    </ReportProvider>
  );
}

function renderTable({ hub = true, run = RUN, reportLens = "failures" } = {}) {
  const openCategory = vi.fn();
  render(
    <InsightsHubContext.Provider
      value={{ inHub: hub, projectId: "p1", setProject: () => {} }}
    >
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            <Report
              openCategory={openCategory}
              run={run}
              reportLens={reportLens}
            />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </InsightsHubContext.Provider>,
  );
  return { openCategory };
}

const rowMenu = (name) =>
  screen.queryByRole("button", { name: `More actions for ${name}` });

beforeEach(() => {
  state.topics = true;
  state.mode = "live";
  state.tracked = [];
  state.trackedReads = [];
  track.mutateAsync.mockReset();
});

describe("a report's category rows in the hub, with Topics live", () => {
  it("offer Track as a topic from each row's ⋯", async () => {
    renderTable();
    expect(rowMenu("Order status")).toBeInTheDocument();
    fireEvent.click(rowMenu("Refunds"));
    const item = await screen.findByRole("menuitem", {
      name: "Track as a topic",
    });
    // Failures reports go to Where AI falls short.
    expect(item).toHaveAttribute(
      "title",
      "Adds it to Topics · Where AI falls short, counted on every new session",
    );
    expect(state.trackedReads.at(-1)).toEqual({
      pid: "p1",
      configId: "cfg-1",
      enabled: true,
    });
  });

  it("open nothing when the ⋯ or its menu is used", async () => {
    track.mutateAsync.mockResolvedValue({
      topic_id: "t1",
      status: "sorting",
      already_exists: false,
    });
    const { openCategory } = renderTable();
    fireEvent.click(rowMenu("Refunds"));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Track as a topic" }),
    );
    await waitFor(() => expect(track.mutateAsync).toHaveBeenCalledTimes(1));
    expect(track.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        project_id: "p1",
        lens: "short",
        name: "Refunds",
        from: {
          kind: "insights",
          config_id: "cfg-1",
          run_id: "run-1",
          category_id: "c1",
        },
      }),
    );
    expect(openCategory).not.toHaveBeenCalled();
    // The row itself still opens its category.
    fireEvent.click(
      screen.getByRole("row", { name: /^Refunds:/, hidden: true }),
    );
    expect(openCategory).toHaveBeenCalledWith("c1");
  });

  it("mark a category already tracked In Topics", () => {
    state.tracked = [
      { category_id: "c2", topic_id: "t2", lens: "short", sorting: false },
    ];
    renderTable();
    const chips = screen.getAllByTestId("in-topics-chip");
    expect(chips).toHaveLength(1);
    expect(
      screen.getByRole("row", { name: /^Order status:/ }),
    ).toContainElement(chips[0]);
  });
});

describe("whose categories a report's are, beside Topics", () => {
  const HOUR_MS = 3600 * 1000;
  const note = () => screen.queryByTestId("own-categories");
  const link = () => screen.queryByRole("link", { name: /in Topics$/ });
  // A report of the past 7 days that read 300 sessions, 30 with a failure.
  const ran = ({ hoursAgo = 2, ...over } = {}) => ({
    ...RUN,
    taxonomy_mode: "discover",
    started_at: new Date(Date.now() - hoursAgo * HOUR_MS).toISOString(),
    scope: { preset: "7D", label: "Past 7D", filters: [] },
    result: { ...RUN.result, excluded: 270 },
    ...over,
  });

  it("says how many it read, and links to the same days in Topics", () => {
    renderTable({ run: ran() });
    expect(note()).toHaveTextContent(
      "The report made these categories itself, from the 300 sessions it read, so they can differ from Topics. Open Where AI falls short in Topics",
    );
    expect(link()).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics?lens=short&days=7",
    );
  });

  it("says that a run again sorts into the categories of an earlier one", () => {
    renderTable({ run: ran({ taxonomy_mode: "classify" }) });
    expect(note()).toHaveTextContent(
      "The report made these categories itself, in an earlier run, so they can differ from Topics.",
    );
  });

  it("links to no other days or sessions than the report read", () => {
    renderTable({ run: ran({ hoursAgo: 30 }) });
    expect(note()).toBeInTheDocument();
    expect(link()).toBeNull();
  });

  it("is said only where Topics groups the same thing", () => {
    renderTable({ run: ran(), reportLens: "custom" });
    expect(note()).toBeNull();
  });

  it("is not said while the project has no Topics", () => {
    state.mode = "off";
    renderTable({ run: ran() });
    expect(screen.getByText("Refunds")).toBeInTheDocument();
    expect(note()).toBeNull();
  });
});

describe("the categories hint", () => {
  const HINT = "Click a category to explore its sessions";

  it("sits in an ⓘ beside the title in the hub, not in a caption", () => {
    renderTable();
    expect(screen.getByText("Refunds")).toBeInTheDocument();
    expect(screen.queryByText(HINT)).toBeNull();
  });

  it("stays a caption on Observe", () => {
    renderTable({ hub: false });
    expect(screen.getByText(HINT)).toBeInTheDocument();
  });
});

describe("a report's category rows without Topics", () => {
  it("have no ⋯ on Observe", () => {
    renderTable({ hub: false });
    expect(screen.getByText("Refunds")).toBeInTheDocument();
    expect(rowMenu("Refunds")).toBeNull();
    expect(state.trackedReads).toEqual([]);
  });

  it("have no ⋯ with the Topics flag off", () => {
    state.topics = false;
    renderTable();
    expect(rowMenu("Refunds")).toBeNull();
    expect(state.trackedReads).toEqual([]);
  });

  it("have no ⋯ until Topics is live", () => {
    state.mode = "backfilling";
    renderTable();
    expect(rowMenu("Refunds")).toBeNull();
    expect(screen.queryByTestId("in-topics-chip")).toBeNull();
  });
});
