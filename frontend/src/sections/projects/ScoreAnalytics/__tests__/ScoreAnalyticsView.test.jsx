import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import {
  BrowserRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import ScoreAnalyticsView from "../ScoreAnalyticsView";
import {
  label,
  overview,
  overviewRow,
  starReport,
  thumbsReport,
} from "./fixtures";

const hook = vi.hoisted(() => ({
  one: [],
  all: [],
  report: null,
  list: null,
  kept: undefined,
  newest: null,
  opened: null,
  header: null,
}));
vi.mock("src/api/project/score-analytics", () => ({
  scoreAnalyticsKeys: { all: ["score-analytics"] },
  fetchNewestTraceId: () => hook.newest(),
  useNewestTraceId: () => "newest-1",
  fetchScoreWritten: vi.fn(),
  useScoreWritten: () => ({}),
  useScoreWhere: () => ({}),
  useScoreAnalytics: (projectId, params, options) => {
    if (!options.enabled) return {};
    hook.one.push({ projectId, params });
    return hook.report;
  },
  useScoreOverview: (projectId, params, options) => {
    // What the list left behind is still there while one score is shown.
    if (!options.enabled) return { data: hook.kept };
    hook.all.push({ projectId, params });
    return hook.list;
  },
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({
    setHeaderConfig: (config) => {
      hook.header = config;
    },
  }),
}));
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: hook.canEdit }),
}));
vi.mock("../OpenedItem", () => ({
  default: ({ opened, label: score }) => {
    hook.opened = opened;
    return <div role="dialog">{score?.name}</div>;
  },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useSdkUrls", () => ({
  useSdkUrls: () => ({ apiUrl: "https://api.own.example" }),
}));
vi.mock("../../LLMTracing/DateRangePill", () => ({
  default: ({ dateFilter, setDateFilter }) => (
    <>
      <span>{dateFilter.dateOption}</span>
      <button
        type="button"
        onClick={() =>
          setDateFilter({
            dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"],
            dateOption: "Custom",
          })
        }
      >
        Pick range
      </button>
    </>
  ),
}));

const theme = createTheme({ palette: palette("light"), typography });
const PAGE = "/dashboard/observe/p1/score-analytics";
const ok = (data) => ({ isLoading: false, isError: false, data });

function Address() {
  const { search } = useLocation();
  return <div data-testid="address">{search}</div>;
}
const address = () =>
  new URLSearchParams(screen.getByTestId("address").textContent);

// The address-state hook writes on top of window.location, so this needs the
// browser's own router.
let queryClient;
const renderView = (route = PAGE, extra = null) => {
  window.history.replaceState({}, "", route);
  queryClient = new QueryClient();
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <BrowserRouter>
          {extra}
          <Routes>
            <Route
              path="/dashboard/observe/:observeId/score-analytics"
              element={
                <HelmetProvider>
                  <ScoreAnalyticsView />
                  <Address />
                </HelmetProvider>
              }
            />
            <Route
              path="*"
              element={<div data-testid="elsewhere">{"elsewhere"}</div>}
            />
          </Routes>
        </BrowserRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};
const lastOne = () => hook.one.at(-1);
const lastAll = () => hook.all.at(-1);
const days = ({ params }) =>
  Math.round(
    (new Date(params.end_date) - new Date(params.start_date)) / 86400000,
  );

beforeEach(() => {
  hook.one = [];
  hook.all = [];
  hook.report = ok(thumbsReport());
  hook.list = ok(overview([overviewRow("t"), overviewRow("c")]));
  hook.kept = undefined;
  hook.newest = vi.fn().mockResolvedValue("newest-1");
  hook.opened = null;
  hook.header = null;
  hook.canEdit = true;
});
afterEach(() => window.history.replaceState({}, "", "/"));

describe("Annotation scores", () => {
  it("opens on all scores, over the last month, with one request", () => {
    renderView();
    expect(lastAll().projectId).toBe("p1");
    expect(lastAll().params).not.toHaveProperty("label_id");
    expect(days(lastAll())).toBeGreaterThanOrEqual(29);
    // From the start of a day, so the numbers do not move with the hours.
    const start = new Date(lastAll().params.start_date);
    expect([start.getHours(), start.getMinutes()]).toEqual([0, 0]);
    expect(hook.one).toHaveLength(0);
    expect(screen.getAllByTestId("score-row")).toHaveLength(2);
    expect(
      screen.getByRole("heading", { level: 1, name: "Annotation scores" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Evals are not among them/)).toBeInTheDocument();
  });

  it("names the browser's tab as the project's", async () => {
    renderView();
    await waitFor(() =>
      expect(document.title).toBe("Observe - Annotation scores"),
    );
  });

  it("falls back to everyone and the last month for an address that says neither", () => {
    const dates = JSON.stringify({
      dateFilter: ["2026-11-08 00:00:00", "2026-11-01 00:00:00"],
      dateOption: "Custom",
    });
    renderView(
      `${PAGE}?source=robots&scoreDateFilter=${encodeURIComponent(dates)}`,
    );
    expect(lastAll().params).not.toHaveProperty("score_source");
    expect(days(lastAll())).toBeGreaterThanOrEqual(29);
    expect(
      screen.getByRole("combobox", { name: "Given by: Everyone" }),
    ).toBeInTheDocument();
    expect(screen.getByText("30D")).toBeInTheDocument();
  });

  it("moves the focus to the title of the score that was opened", () => {
    renderView();
    fireEvent.click(screen.getAllByTestId("score-row")[0]);
    expect(address().get("score")).toBe("t");
    const title = screen.getByRole("heading", { level: 1 });
    expect(title).toHaveTextContent("Helpful: 75% thumbs up");
    expect(title).toHaveFocus();
  });

  it.each([
    [null, "Nobody has given Quality yet"],
    ["2026-07-01T10:00:00Z", "No Quality answers in this range"],
  ])(
    "moves it to what is said of an opened score without answers, last given %s",
    (lastAt, said) => {
      hook.list = ok(
        overview([overviewRow("t")], { unscored: [label("s")] }),
      );
      hook.report = ok(
        starReport([0, 0, 0, 0, 0], { details: { last_at: lastAt } }),
      );
      renderView();
      fireEvent.click(screen.getByRole("link", { name: "Quality" }));
      expect(screen.getByRole("heading", { name: said })).toHaveFocus();
    },
  );

  it("leaves the focus where it was when a score's own page is loaded", () => {
    renderView(`${PAGE}?score=t`);
    expect(screen.getByRole("heading", { level: 1 })).not.toHaveFocus();
  });

  it("reads again for Reload and Auto refresh of the header", async () => {
    renderView();
    const read = vi.spyOn(queryClient, "invalidateQueries");
    expect(hook.header.text).toBe("Annotation scores");
    // The header leaves the lists alone when the page has done it.
    await act(async () => {
      expect(hook.header.refreshData()).toBe(true);
    });
    expect(read).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledWith({ queryKey: ["score-analytics"] });
    const refresh = (detail) =>
      act(() => {
        window.dispatchEvent(
          new CustomEvent("observe-list-refresh", { detail }),
        );
      });
    refresh({ observeId: "p1" });
    expect(read).toHaveBeenCalledTimes(2);
    // Another project's, or meant for the Trace list alone.
    refresh({ observeId: "p2" });
    refresh({ observeId: "p1", passive: true, target: "trace" });
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("leads from one score to the next, with the dates", () => {
    renderView(`${PAGE}?score=t&compare=c&shown=people&source=human`);
    fireEvent.click(
      screen.getByRole("button", { name: "Helpful, show another score" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: /Quality/ }));
    expect(address().get("score")).toBe("s");
    expect(address().get("source")).toBe("human");
    expect(address().has("compare")).toBe(false);
    expect(address().has("shown")).toBe(false);
  });

  it("knows the name of the row that was pressed before the score is read", () => {
    hook.report = { isLoading: true, isError: false, data: undefined };
    hook.kept = overview([overviewRow("t")]);
    renderView(`${PAGE}?score=t`);
    expect(
      screen.getByRole("navigation", { name: "Annotation scores" }),
    ).toHaveTextContent("Annotation scores/Helpful");
  });

  it("opens the score of a row, and leads back, with source and dates", () => {
    const dates = encodeURIComponent(
      JSON.stringify({
        dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"],
        dateOption: "Custom",
      }),
    );
    renderView(`${PAGE}?source=human&scoreDateFilter=${dates}`);
    fireEvent.click(screen.getAllByTestId("score-row")[0]);
    expect(address().get("score")).toBe("t");
    expect(lastOne().params).toMatchObject({
      label_id: "t",
      score_source: "human",
      start_date: new Date(2026, 9, 1).toISOString(),
      end_date: new Date(2026, 9, 8).toISOString(),
    });
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Helpful: 75% thumbs up",
    );

    const crumb = screen.getByRole("navigation", { name: "Annotation scores" });
    expect(crumb).toHaveTextContent("Annotation scores/Helpful");
    fireEvent.click(
      within(crumb).getByRole("link", { name: "Annotation scores" }),
    );
    expect(address().has("score")).toBe(false);
    expect(address().get("source")).toBe("human");
    expect(address().has("scoreDateFilter")).toBe(true);
    expect(screen.getAllByTestId("score-row")).toHaveLength(2);
  });

  it("reads the score and comparison from the address", () => {
    renderView(`${PAGE}?score=t&compare=c`);
    expect(lastOne().params).toMatchObject({
      label_id: "t",
      compare_label_id: "c",
    });
    // The days are the reader's own.
    expect(lastOne().params.timezone).toBeTruthy();
    expect(hook.all).toHaveLength(0);
  });

  it("falls back to all scores from an address that names no score", () => {
    hook.report = {
      isLoading: false,
      isError: true,
      error: { statusCode: 400, result: "label_id: Must be a valid UUID." },
      data: undefined,
    };
    renderView(`${PAGE}?score=abc`);
    expect(address().has("score")).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "That score is not in this project",
    );
  });

  it("offers a year where the range is longer, and asks for nothing", () => {
    const dates = encodeURIComponent(
      JSON.stringify({
        dateFilter: ["2024-01-01 00:00:00", "2026-01-01 00:00:00"],
        dateOption: "Custom",
      }),
    );
    renderView(`${PAGE}?scoreDateFilter=${dates}`);
    expect(hook.all).toHaveLength(0);
    fireEvent.click(
      screen.getByRole("button", { name: "Show the last 12 months" }),
    );
    expect(days(lastAll())).toBeGreaterThanOrEqual(364);
    expect(days(lastAll())).toBeLessThanOrEqual(367);
  });

  it("shows and names its own range where the address has none to read", () => {
    renderView(`${PAGE}?scoreDateFilter=nonsense`);
    expect(days(lastAll())).toBeGreaterThanOrEqual(30);
    expect(screen.getByText("30D")).toBeInTheDocument();
  });

  it("does not compare a score with itself", () => {
    renderView(`${PAGE}?score=t&compare=t`);
    expect(lastOne().params).not.toHaveProperty("compare_label_id");
  });

  it("falls back to all scores when the project does not have the one named", () => {
    hook.report = {
      isLoading: false,
      isError: true,
      error: { code: "not_found", result: "Score not found." },
      data: undefined,
    };
    renderView(`${PAGE}?score=gone&compare=gone2`);
    expect(address().has("score")).toBe(false);
    expect(address().has("compare")).toBe(false);
    expect(screen.getByRole("status")).toHaveTextContent(
      "That score is not in this project",
    );
    expect(screen.getAllByTestId("score-row")).toHaveLength(2);
  });

  it("does not show another score's numbers while one loads", () => {
    // What the hook keeps from the score shown before.
    renderView(`${PAGE}?score=c`);
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
  });

  it("sends a picked date range", () => {
    renderView();
    fireEvent.click(screen.getByRole("button", { name: "Pick range" }));
    expect(lastAll().params.start_date).toBe(
      new Date(2026, 9, 1).toISOString(),
    );
    expect(lastAll().params.end_date).toBe(new Date(2026, 9, 8).toISOString());
  });

  it("filters by who gave the scores", () => {
    renderView();
    const field = screen.getByRole("combobox", { name: "Given by: Everyone" });
    expect(field).toHaveTextContent("Given by Everyone");
    const pick = (name) => {
      fireEvent.mouseDown(screen.getByRole("combobox", { name: /^Given by/ }));
      const options = within(screen.getByRole("listbox"));
      const names = options.getAllByRole("option").map((o) => o.textContent);
      fireEvent.click(options.getByRole("option", { name }));
      return names;
    };
    // Only the givers there are, with how many each gave.
    expect(pick(/^End users/)).toEqual([
      "Everyone",
      "People8",
      "Asha Rao5",
      "Ben Ortiz3",
      "End users4",
    ]);
    expect(lastAll().params.score_source).toBe("end_user");
    expect(lastAll().params).not.toHaveProperty("annotator_id");
    pick(/^Ben Ortiz/);
    expect(lastAll().params).toMatchObject({
      score_source: "human",
      annotator_id: "ben",
    });
    expect(
      screen.getByRole("combobox", { name: "Given by: Ben Ortiz" }),
    ).toBeInTheDocument();
    pick("Everyone");
    expect(lastAll().params).not.toHaveProperty("score_source");
    expect(lastAll().params).not.toHaveProperty("annotator_id");
  });

  it("compares with a second score, and stops", () => {
    hook.report = ok(
      starReport([1, 0, 0, 1, 2], {
        details: { compare_with: [{ ...label("b"), n: null }] },
      }),
    );
    renderView(`${PAGE}?score=s`);
    const pick = (field, name) => {
      fireEvent.mouseDown(screen.getByRole("combobox", { name: field }));
      fireEvent.click(
        within(screen.getByRole("listbox")).getByRole("option", { name }),
      );
    };
    // The part opens only when it is asked for.
    expect(screen.queryByText("Against another score")).toBeNull();
    pick("Compare with another score", "accuracy");
    expect(lastOne().params.compare_label_id).toBe("b");
    expect(
      screen.getByRole("heading", { name: "Against another score" }),
    ).toBeInTheDocument();
    pick("Compared with accuracy", "No comparison");
    expect(lastOne().params).not.toHaveProperty("compare_label_id");
  });

  it("says what scores are, and how to begin, where there are none", async () => {
    hook.list = ok(
      overview([], {
        n: 0,
        given_by: [],
        unscored: [label("t"), label("s")],
      }),
    );
    renderView();
    expect(
      screen.getByText("No scores in this project yet"),
    ).toBeInTheDocument();
    // The example works as it is written: a trace and a score there are.
    expect(screen.getByText(/"source_id": "newest-1"/)).toHaveTextContent(
      /"label_id": "t",\s*"value": \{"value": "up"\}/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Quality" }));
    expect(screen.getByText(/"label_id": "s"/)).toBeInTheDocument();
    expect(screen.getByText(/A score is what a person/)).toBeInTheDocument();
    // The newest trace opens here, with the form at hand.
    fireEvent.click(
      screen.getByRole("button", { name: "Annotate the newest trace" }),
    );
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(hook.opened).toMatchObject({
      annotate: true,
      entries: [{ item: { source_type: "trace", trace_id: "newest-1" } }],
    });
    expect(
      screen.getByRole("link", { name: "Set up an annotation queue" }),
    ).toHaveAttribute("href", "/dashboard/annotations/queues");
    // The request goes to this install.
    expect(
      screen.getByText(/https:\/\/api\.own\.example\/model-hub\/scores\//),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("score-row")).toBeNull();
    // Nothing to narrow down.
    expect(screen.queryByRole("combobox", { name: /^Given by/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Pick range" })).toBeNull();
  });

  it.each([
    ["there is no trace", () => Promise.resolve(null)],
    ["the traces cannot be read", () => Promise.reject(new Error("away"))],
  ])("leads to the traces where %s", async (_, answer) => {
    hook.list = ok(
      overview([], { n: 0, given_by: [], unscored: [label("t")] }),
    );
    hook.newest = answer;
    renderView();
    fireEvent.click(
      screen.getByRole("button", { name: "Annotate the newest trace" }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("elsewhere")).toBeInTheDocument(),
    );
    expect(window.location.pathname).toBe("/dashboard/observe/p1/llm-tracing");
  });

  it("does not offer to annotate to somebody who may only read", () => {
    hook.canEdit = false;
    hook.list = ok(
      overview([], { n: 0, given_by: [], unscored: [label("t")] }),
    );
    renderView();
    expect(screen.queryByRole("button", { name: /Annotate/ })).toBeNull();
    expect(
      screen.getByRole("link", { name: "Set up an annotation queue" }),
    ).toBeInTheDocument();
  });

  it("begins with a label where there is none to annotate with", () => {
    hook.list = ok(overview([], { n: 0, given_by: [] }));
    renderView();
    expect(screen.getByRole("link", { name: "Make a label" })).toHaveAttribute(
      "href",
      "/dashboard/annotations/labels",
    );
    // The one way that works is the only one offered.
    expect(screen.queryByRole("button", { name: /Annotate/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /queue/ })).toBeNull();
  });

  it("offers ways to give a score nobody has given, with its own id", async () => {
    hook.report = ok(
      starReport([0, 0, 0, 0, 0], { details: { last_at: null } }),
    );
    renderView(`${PAGE}?score=s`);
    expect(
      screen.getByText("Nobody has given Quality yet"),
    ).toBeInTheDocument();
    expect(screen.getByText(/"label_id": "s"/)).toHaveTextContent(
      /"value": \{"rating": 4\}/,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Annotate the newest trace" }),
    );
    expect(await screen.findByRole("dialog")).toHaveTextContent("Quality");
  });

  it("offers the range that has scores where this one has none", () => {
    hook.list = ok(overview([], { n: 0, last_at: "2026-09-10T08:00:00Z" }));
    renderView();
    expect(
      screen.getByText("The last one was given on 10 September 2026."),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: /^Show \d+ Aug to 10 Sep 2026$/ }),
    );
    const { start_date: start, end_date: end } = lastAll().params;
    const last = new Date("2026-09-10T08:00:00Z");
    expect(new Date(start) < last && last < new Date(end)).toBe(true);
    expect(address().has("scoreDateFilter")).toBe(true);
  });

  it("does not call a project new whose names are not all listed", () => {
    hook.list = ok(overview([], { n: 0, labels_truncated: true }));
    renderView();
    expect(screen.getByText("No scores in this range")).toBeInTheDocument();
    expect(screen.queryByText("No scores in this project yet")).toBeNull();
  });

  it("offers everyone's scores where the chosen source gave none", () => {
    hook.list = ok(overview([], { n: 0 }));
    renderView(`${PAGE}?source=api`);
    expect(
      screen.getByText("No scores from the API in this range"),
    ).toBeInTheDocument();
    // The server looks for one only so long: that there is none is not said.
    expect(screen.queryByText(/outside it/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /everyone/i }));
    expect(address().has("source")).toBe(false);
    expect(lastAll().params).not.toHaveProperty("score_source");
  });

  it("names the giver beside the scores that one did not give", () => {
    hook.list = ok(
      overview([overviewRow("t")], {
        unscored: [{ id: "c", name: "Verdict" }],
      }),
    );
    const { unmount } = renderView(`${PAGE}?source=end_user`);
    expect(
      screen.getByText(/End users did not give these in this range/),
    ).toBeInTheDocument();
    unmount();
    renderView(`${PAGE}?person=asha`);
    expect(
      screen.getByText(/Asha Rao did not give these in this range/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Nobody gave/)).toBeNull();
  });

  it("does not call a range empty that was only looked through in part", () => {
    hook.list = ok(
      overview([], {
        n: 0,
        counted_from: new Date(2026, 10, 14, 9, 12).toISOString(),
        last_at: "2026-11-10T08:00:00Z",
      }),
    );
    renderView(`${PAGE}?source=human`);
    expect(
      screen.getByText("No scores from people since 14 November, 09:12"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The last one was given on 10 November 2026."),
    ).toBeInTheDocument();
  });

  it("names the one score that has none in this range", () => {
    hook.report = ok(
      thumbsReport({
        distribution: { n: 0, categories: [], category_items: [] },
        details: { last_at: "2026-09-10T08:00:00Z" },
      }),
    );
    renderView(`${PAGE}?score=t`);
    expect(screen.getAllByText(/Helpful/).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: /^Show/ })).toBeInTheDocument();
  });

  it("says from when on it counts where a score was given very often", () => {
    hook.report = ok(
      thumbsReport({
        counted_from: new Date(2026, 10, 14, 9, 12).toISOString(),
      }),
    );
    renderView(`${PAGE}?score=t`);
    expect(screen.getByRole("note")).toHaveTextContent(
      /more answers than one page counts.*given since.*14/,
    );
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(
      "Helpful: 75% thumbs up",
    );
  });

  it("shows no truncation notes when nothing was cut", () => {
    const { unmount } = renderView();
    expect(screen.getAllByTestId("score-row")).toHaveLength(2);
    expect(screen.queryByText(/more scores than are listed/i)).toBeNull();
    expect(screen.queryByRole("note")).toBeNull();
    unmount();
    renderView(`${PAGE}?score=t`);
    expect(screen.getAllByTestId("score-bar")).toHaveLength(2);
    expect(screen.queryByText(/most frequent values/i)).toBeNull();
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("offers a shorter range where the other score was given too often", () => {
    hook.report = {
      isLoading: false,
      isError: true,
      error: {
        code: "too_many_scores",
        result:
          "More than 50,000 scores in this window; narrow the date range or filters.",
      },
      data: undefined,
    };
    const shown = () => days(lastOne());
    renderView(`${PAGE}?score=t`);
    expect(screen.getByText(/More than 50,000 scores/)).toBeInTheDocument();
    const shorter = () => screen.queryByRole("button", { name: /^Show \d/ });
    fireEvent.click(shorter());
    expect(shown()).toBe(7);
    fireEvent.click(shorter());
    expect(shown()).toBe(1);
    // A day is the shortest it offers.
    expect(shorter()).toBeNull();
  });

  it("shows loading and error states", () => {
    hook.list = { isLoading: true, isError: false, data: undefined };
    const { unmount } = renderView();
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    unmount();
    const refetch = vi.fn();
    hook.list = {
      isLoading: false,
      isError: true,
      error: { result: "Too many scores; narrow the date range." },
      data: undefined,
      refetch,
    };
    renderView();
    expect(screen.getByText(/narrow the date range/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry|try again/i }));
    expect(refetch).toHaveBeenCalled();
  });

  it("says that the dates are the scores' own and list filters do not apply", () => {
    renderView();
    expect(
      screen.getByLabelText(
        /when a score was given.*filters of the Trace list do not apply/,
      ),
    ).toBeInTheDocument();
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
    renderView(`${PAGE}?score=t`, <ProjectSwitcher />);
    expect(lastOne()).toMatchObject({
      projectId: "p1",
      params: { label_id: "t" },
    });

    hook.list = ok(overview([overviewRow("t", { label: label("s") })]));
    fireEvent.click(screen.getByRole("button", { name: "Switch project" }));
    expect(lastAll().projectId).toBe("p2");
    expect(hook.one.every((call) => call.projectId === "p1")).toBe(true);
    expect(screen.getByTestId("score-row")).toHaveTextContent("Quality");
  });
});
