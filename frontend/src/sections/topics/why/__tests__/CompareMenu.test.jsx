import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: paths go through the real apiPath, which
// refuses one the generated contract does not list.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import ScopeMenus from "../ScopeMenus";
import { compareTip, compareValue } from "../CompareMenu";
import {
  baselineWord,
  comparedMarkerId,
  explanationRequest,
  filterText,
  openedFiltered,
  recentMarkers,
  scopeFilters,
} from "../whyApi";
import {
  RELEASE_COMPARE,
  SCOPE_FILTERS,
  comparedExplanation,
  explanation,
  noiseExplanation,
  scopedExplanation,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });
const DAY_MS = 24 * 60 * 60 * 1000;
const daysAgo = (days) => new Date(Date.now() - days * DAY_MS).toISOString();

const marker = (id, name, at) => ({
  id,
  project_id: "p1",
  kind: "release",
  name,
  at,
  source: "api",
  metadata: {},
  created_at: at,
});

function Opened() {
  const { explanationId } = useParams();
  return <div>{`opened ${explanationId}`}</div>;
}

function menuTree({ client, role, projectId, saved }) {
  return (
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ authenticated: true, role }}>
          <MemoryRouter initialEntries={["/here"]}>
            <Routes>
              <Route
                path="/here"
                element={
                  <ScopeMenus
                    explanation={saved}
                    projectId={projectId}
                    onAddMarker={vi.fn()}
                  />
                }
              />
              <Route
                path="/dashboard/insights/:observeId/reports/why/:explanationId"
                element={<Opened />}
              />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

// `moveTo` shows the menu for another project's explanation, as the page
// does when the user opens one.
function renderMenu(role = "Member") {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const view = render(
    menuTree({ client, role, projectId: "p1", saved: explanation() }),
  );
  const moveTo = (projectId, saved) =>
    view.rerender(menuTree({ client, role, projectId, saved }));
  return { ...view, moveTo };
}

// A POST that answers only when the test says so.
function heldPost() {
  const held = {};
  vi.mocked(axios.post).mockReturnValue(
    new Promise((resolve, reject) => {
      held.resolve = resolve;
      held.reject = reject;
    }),
  );
  return held;
}

// Lets a held POST's answer run all the way through before asserting what
// it did not do.
async function settle(answer) {
  await act(async () => {
    answer();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

// Named by what it compares now: "Compare When it started: Nov 25".
const compareButton = () => screen.getByRole("button", { name: /^Compare / });

beforeEach(() => {
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.post).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Compare, before a release", () => {
  it("lists releases and starts the comparison before the chosen one", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            marker("m1", "v1.4.2", daysAgo(2)),
            marker("m0", "v1.3.0", daysAgo(40)),
          ],
        },
      },
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: { result: { id: "e2", status: "pending" } },
    });
    renderMenu();
    // Nothing is read until the menu opens.
    expect(axios.get).not.toHaveBeenCalled();
    fireEvent.click(compareButton());
    const item = await screen.findByRole("menuitem", {
      name: /^Before v1\.4\.2/,
    });
    // Asks for the recent list only; the default list stays the full one.
    expect(axios.get).toHaveBeenCalledWith("/tracer/why/markers/", {
      params: { project_id: "p1", recent: 1 },
      signal: expect.anything(),
      // The menu says a refusal itself.
      upgradeRefusalHandled: true,
    });
    // Older than 30 days: not offered.
    expect(
      screen.queryByRole("menuitem", { name: /^Before v1\.3\.0/ }),
    ).toBeNull();

    fireEvent.click(item);
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledWith("/tracer/why/explanations/", {
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
      compare: "before_marker",
      marker_id: "m1",
    });
    expect(await screen.findByText("opened e2")).toBeInTheDocument();
  });

  it("says so when there are no recent releases", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [] } },
    });
    renderMenu();
    fireEvent.click(compareButton());
    expect(
      await screen.findByText("No releases in the last 30 days"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Add a release marker" }),
    ).toBeInTheDocument();
  });

  it("is not offered to a viewer, who can't start an explanation", () => {
    renderMenu("Viewer");
    expect(compareButton()).toBeDisabled();
  });

  it("names what it compares now, with the days either side on hover", async () => {
    renderMenu();
    const button = compareButton();
    expect(button).toHaveAccessibleName("Compare When it started: Nov 25");
    expect(button).toHaveTextContent(/^Compare When it started: Nov 25$/);
    fireEvent.mouseOver(button);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Changed Nov 24, 22:00 UTC · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it("offers the 10 newest past releases from one read", async () => {
    const hourAhead = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    vi.mocked(axios.get).mockResolvedValue({
      data: {
        result: {
          markers: [
            marker("next", "r-next", hourAhead),
            ...Array.from({ length: 12 }, (_, i) =>
              marker(`m${i}`, `r${i}`, daysAgo(i + 1)),
            ),
            marker("old", "r-old", daysAgo(31)),
          ],
        },
      },
    });
    renderMenu();
    fireEvent.click(compareButton());
    const rows = await screen.findAllByRole("menuitem", { name: /^Before / });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(rows).toHaveLength(10);
    expect(rows[0]).toHaveTextContent(/^Before r0/);
    expect(rows[9]).toHaveTextContent(/^Before r9/);
    for (const name of [/^Before r1[01]/, /^Before r-next/, /^Before r-old/]) {
      expect(screen.queryByRole("menuitem", { name })).toBeNull();
    }
  });

  it("neither opens nor reports a comparison that answers after the user moved on", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(compareButton()).toBeDisabled();
    // Measure waits for the same start, so it cannot open a second one.
    const measure = screen.getByTestId("why-scope-measure");
    expect(measure).toBeDisabled();
    fireEvent.click(measure);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(axios.post).toHaveBeenCalledTimes(1);

    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    await settle(() =>
      post.resolve({ data: { result: { id: "e2", status: "pending" } } }),
    );
    expect(compareButton()).toBeEnabled();
    expect(screen.getByTestId("why-scope-measure")).toBeEnabled();
    expect(screen.queryByText("opened e2")).toBeNull();
  });

  it("drops a pending comparison after the user leaves and comes back", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(compareButton()).toBeDisabled();

    // Another explanation can start its own comparison at once.
    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    expect(compareButton()).toBeEnabled();
    // Back to the first: the comparison left behind is not resumed.
    moveTo("p1", explanation());
    expect(compareButton()).toBeEnabled();

    await settle(() =>
      post.resolve({ data: { result: { id: "e2", status: "pending" } } }),
    );
    expect(screen.queryByText("opened e2")).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(compareButton()).toBeEnabled();
  });

  it("says nothing of a failed comparison once the user has moved on", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: [marker("m1", "v1.4.2", daysAgo(2))] } },
    });
    const post = heldPost();
    const { moveTo } = renderMenu();
    fireEvent.click(compareButton());
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Before v1\.4\.2/ }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));

    moveTo("p2", explanation({ id: "e9", project_id: "p2" }));
    await settle(() => post.reject(new Error("Network Error")));
    expect(compareButton()).toBeEnabled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});

describe("explanationRequest", () => {
  it("asks the saved question again, without compare by default", () => {
    const body = explanationRequest(explanation());
    expect(body).toEqual({
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    });
    expect(body).not.toHaveProperty("compare");
    expect(body).not.toHaveProperty("marker_id");
  });

  it("asks a comparison again with one side's length, not both", () => {
    const body = explanationRequest(comparedExplanation(), { markerId: "m1" });
    expect(body).toEqual({
      project_id: "p1",
      metric: {
        type: "eval_metric",
        id: "7d9f3c1e-0000-4000-8000-000000000001",
      },
      start: RELEASE_COMPARE.before.start,
      end: RELEASE_COMPARE.before.end,
      bucket: "hour",
      compare: "before_marker",
      marker_id: "m1",
    });
  });

  it("asks a scoped question again inside the same filters", () => {
    const body = explanationRequest(scopedExplanation(), { markerId: "m1" });
    expect(body.scope).toEqual({ filters: SCOPE_FILTERS });
    expect(body.metric).toEqual({ type: "system_metric", id: "error_rate" });
    expect(body.compare).toBe("before_marker");
  });

  it("leaves out filters the page cannot read", () => {
    const saved = scopedExplanation();
    saved.request.scope.filters = [
      ...SCOPE_FILTERS,
      { key: "language", op: "eq", value: "x" },
      { key: "attr:", op: "eq", value: "x" },
      { key: "attr:tier", op: "contains", value: "x" },
      { key: "attr:tier", op: "eq", value: 3 },
      null,
    ];
    expect(scopeFilters(saved)).toEqual(SCOPE_FILTERS);
    expect(explanationRequest(saved).scope).toEqual({ filters: SCOPE_FILTERS });
    saved.request.scope.filters = [null];
    expect(explanationRequest(saved)).not.toHaveProperty("scope");
  });
});

describe("Scope words", () => {
  it("names a filter by its attribute, or the service", () => {
    expect(filterText(SCOPE_FILTERS[0])).toBe("Language is Spanish");
    expect(filterText(SCOPE_FILTERS[1])).toBe("Service is checkout");
  });

  it("counts the page as opened filtered only with a non-empty filter list", () => {
    expect(openedFiltered({ filters: [{ key: "attr:a" }] })).toBe(true);
    expect(openedFiltered({ filters: [] })).toBe(false);
    expect(openedFiltered({ filters: "x" })).toBe(false);
    expect(openedFiltered(null)).toBe(false);
    expect(openedFiltered(undefined)).toBe(false);
  });
});

describe("A saved comparison", () => {
  it("names the release it was compared against", () => {
    expect(comparedMarkerId(comparedExplanation())).toBe("m1");
    expect(comparedMarkerId(explanation())).toBeNull();
  });

  it("says what it was read against, from its sources", () => {
    expect(baselineWord(comparedExplanation())).toBe(
      "Before and after v1.4.2; fewer than four weeks before it, so no same-weekday baseline",
    );
    expect(baselineWord(explanation())).toBe("");
  });

  it("names the release when its sources have no baseline row", () => {
    const saved = comparedExplanation();
    saved.result.sources = saved.result.sources.filter(
      (source) => source.source !== "baseline",
    );
    expect(baselineWord(saved)).toBe("Before and after v1.4.2");
  });
});

describe("What Compare names", () => {
  it("names the first day after a change found in the series", () => {
    expect(compareValue(explanation())).toBe("When it started: Nov 25");
    expect(compareTip(explanation())).toBe(
      "Changed Nov 24, 22:00 UTC · Before Nov 18–24 · After Nov 25–Dec 1",
    );
  });

  it("names the release a saved comparison was read around", () => {
    expect(compareValue(comparedExplanation())).toBe("Before v1.4.2");
    const unnamed = comparedExplanation();
    unnamed.request.compare = { ...RELEASE_COMPARE, name: "" };
    expect(compareValue(unnamed)).toBe("Before a release");
  });

  it("names the whole window, to its last day, when nothing moved", () => {
    expect(compareValue(noiseExplanation())).toBe("Nov 18–Dec 1");
    expect(compareTip(noiseExplanation())).toBe(
      "The whole window, Nov 18–Dec 1",
    );
  });
});

describe("recentMarkers", () => {
  it("keeps the 10 newest from the last 30 days, latest first", () => {
    const now = Date.parse("2026-12-07T00:00:00Z");
    const at = (days) => new Date(now - days * DAY_MS).toISOString();
    const markers = [
      // Timed after now: not offered yet.
      marker("next", "v-next", at(-0.01)),
      ...Array.from({ length: 12 }, (_, i) =>
        marker(`m${i}`, `v${i}`, at(i + 1)),
      ),
      marker("old", "v-old", at(31)),
    ].reverse();
    const kept = recentMarkers(markers, now);
    expect(kept.map((m) => m.id)).toEqual(
      Array.from({ length: 10 }, (_, i) => `m${i}`),
    );
  });
});
