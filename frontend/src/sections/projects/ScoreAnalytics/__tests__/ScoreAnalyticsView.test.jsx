import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import ScoreAnalyticsView from "../ScoreAnalyticsView";

const hook = vi.hoisted(() => ({ calls: [], response: null }));
vi.mock("src/api/project/score-analytics", () => ({
  useScoreAnalytics: (projectId, params) => {
    hook.calls.push({ projectId, params });
    return hook.response;
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/imagine/widgets/WidgetBarChart", () => ({
  default: () => <div data-testid="bar-chart" />,
}));
vi.mock("src/components/imagine/widgets/WidgetLineChart", () => ({
  default: () => <div data-testid="line-chart" />,
}));
vi.mock("src/components/imagine/widgets/WidgetHeatmap", () => ({
  default: () => <div data-testid="heatmap-chart" />,
}));
vi.mock("src/sections/projects/DateTimeRangePicker", () => ({
  default: ({ setParentDateFilter, setDateOption }) => (
    <button
      type="button"
      onClick={() => {
        setDateOption("Custom");
        setParentDateFilter(["2026-10-01 00:00:00", "2026-10-08 00:00:00"]);
      }}
    >
      Pick range
    </button>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });

const LABELS = [
  { id: "a", name: "helpfulness", type: "numeric" },
  { id: "b", name: "accuracy", type: "numeric" },
];

const okResponse = {
  isLoading: false,
  isError: false,
  data: {
    labels: LABELS,
    window: { start: "x", end: "y" },
    distribution: {
      label: LABELS[0],
      kind: "numeric",
      n: 4,
      mean: 6.25,
      min: 2,
      max: 10,
      buckets: [{ lower: 0, upper: 10, count: 4 }],
      categories: [],
    },
    trend: [{ date: "2026-11-01", n: 4, mean: 6.25, ratios: [] }],
    agreement: null,
  },
};

const renderView = (route = "/dashboard/observe/p1/score-analytics") =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[route]}>
        <Routes>
          <Route
            path="/dashboard/observe/:observeId/score-analytics"
            element={<ScoreAnalyticsView />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );

const lastParams = () => hook.calls[hook.calls.length - 1].params;

beforeEach(() => {
  hook.calls = [];
  hook.response = okResponse;
});

describe("ScoreAnalyticsView", () => {
  it("defaults to the first score and the Observe date window", () => {
    renderView();
    expect(hook.calls[hook.calls.length - 1].projectId).toBe("p1");
    expect(lastParams().label_id).toBe("a");
    expect(lastParams().start_date).toMatch(/(Z|[+-]\d{2}:\d{2})$/);
    expect(lastParams().end_date).toMatch(/(Z|[+-]\d{2}:\d{2})$/);
    expect(lastParams().compare_label_id).toBeUndefined();
    expect(screen.getByTestId("bar-chart")).toBeInTheDocument();
    expect(screen.getByTestId("line-chart")).toBeInTheDocument();
    expect(
      screen.getByText(/Pick a second score to compare/i),
    ).toBeInTheDocument();
  });

  it("reads the score and comparison from the URL", () => {
    renderView("/dashboard/observe/p1/score-analytics?score=b&compare=a");
    expect(lastParams().label_id).toBe("b");
    expect(lastParams().compare_label_id).toBe("a");
  });

  it("drops a score id the project doesn't have", () => {
    renderView(
      "/dashboard/observe/p1/score-analytics?score=gone&compare=gone2",
    );
    expect(lastParams().label_id).toBe("a");
    expect(lastParams().compare_label_id).toBeUndefined();
  });

  it("recovers from a not-found score in the URL", () => {
    hook.response = {
      isLoading: false,
      isError: true,
      error: { code: "not_found", result: "Score not found." },
      data: undefined,
    };
    renderView("/dashboard/observe/p1/score-analytics?score=gone");
    expect(lastParams().label_id).toBeUndefined();
  });

  it("sends a picked date range", () => {
    renderView();
    fireEvent.click(screen.getByRole("button", { name: "Pick range" }));
    expect(lastParams().start_date).toMatch(
      /^2026-10-01T00:00:00\.000[+-]\d{2}:\d{2}$/,
    );
    expect(lastParams().end_date).toMatch(
      /^2026-10-08T00:00:00\.000[+-]\d{2}:\d{2}$/,
    );
    expect(new Date(lastParams().start_date).toISOString()).toBe(
      new Date(2026, 9, 1, 0, 0, 0).toISOString(),
    );
    expect(new Date(lastParams().end_date).toISOString()).toBe(
      new Date(2026, 9, 8, 0, 0, 0).toISOString(),
    );
  });

  it("filters by score source", () => {
    renderView();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Source" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: "End user",
      }),
    );
    expect(lastParams().score_source).toBe("end_user");
  });

  it("compares with a second score", () => {
    renderView();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Compare with" }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByRole("option", {
        name: "accuracy",
      }),
    );
    expect(lastParams().compare_label_id).toBe("b");
  });

  it("shows an empty state when the project has no scores", () => {
    hook.response = {
      ...okResponse,
      data: { ...okResponse.data, labels: [], distribution: null, trend: [] },
    };
    renderView();
    expect(
      screen.getByText(/No scores in this project yet/i),
    ).toBeInTheDocument();
  });

  it("shows loading and error states", () => {
    hook.response = { isLoading: true, isError: false, data: undefined };
    const { unmount } = renderView();
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    unmount();
    hook.response = {
      isLoading: false,
      isError: true,
      error: { result: "Too many scores; narrow the date range." },
      data: undefined,
      refetch: vi.fn(),
    };
    renderView();
    expect(screen.getByText(/narrow the date range/i)).toBeInTheDocument();
  });
  it("says the Observe filters do not narrow the scores", () => {
    renderView();
    expect(
      screen.getByText(/Unfiltered: the Observe filters do not apply here/i),
    ).toBeInTheDocument();
  });

  it("says when the score name list or the categories are cut", () => {
    hook.response = {
      ...okResponse,
      data: {
        ...okResponse.data,
        labels_truncated: true,
        distribution: {
          ...okResponse.data.distribution,
          kind: "categorical",
          categories: [
            { value: "pass", count: 3 },
            { value: "fail", count: 1 },
          ],
          categories_truncated: true,
        },
      },
    };
    renderView();
    expect(
      screen.getByText(/Only the first 2 score names are listed/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Only the 2 most frequent values are shown/i),
    ).toBeInTheDocument();
  });

  it("shows no truncation notes when nothing was cut", () => {
    renderView();
    expect(screen.queryByText(/score names are listed/i)).toBeNull();
    expect(screen.queryByText(/most frequent values/i)).toBeNull();
  });

  it("starts from the new project's scores after a project switch", () => {
    function ProjectSwitcher() {
      const navigate = useNavigate();
      return (
        <button
          type="button"
          onClick={() => navigate("/dashboard/observe/p2/score-analytics")}
        >
          Switch project
        </button>
      );
    }

    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/observe/p1/score-analytics"]}>
          <ProjectSwitcher />
          <Routes>
            <Route
              path="/dashboard/observe/:observeId/score-analytics"
              element={<ScoreAnalyticsView />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );

    expect(lastParams().label_id).toBe("a");

    const p2Label = { id: "c", name: "groundedness", type: "numeric" };
    hook.response = {
      ...okResponse,
      data: {
        ...okResponse.data,
        labels: [p2Label],
        distribution: { ...okResponse.data.distribution, label: p2Label },
      },
    };

    fireEvent.click(screen.getByRole("button", { name: "Switch project" }));

    const firstP2Call = hook.calls.find((call) => call.projectId === "p2");
    expect(firstP2Call).toBeDefined();
    expect(firstP2Call.params.label_id).toBeUndefined();

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Score" }));
    const listbox = screen.getByRole("listbox");
    expect(
      within(listbox).queryByRole("option", { name: "helpfulness" }),
    ).toBeNull();
    expect(
      within(listbox).getByRole("option", { name: "groundedness" }),
    ).toBeInTheDocument();
  });

  it("drops an auto-selected score the project no longer has", () => {
    const buildTree = () => (
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/observe/p1/score-analytics"]}>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId/score-analytics"
              element={<ScoreAnalyticsView />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    );

    const { rerender } = render(buildTree());
    expect(lastParams().label_id).toBe("a");

    hook.response = {
      isLoading: false,
      isError: true,
      error: { statusCode: 404, result: "Score not found." },
      data: undefined,
    };

    rerender(buildTree());
    expect(lastParams().label_id).toBeUndefined();
  });
});
