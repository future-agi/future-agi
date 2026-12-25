// The Paths page on answers of the server, through the real axios instance
// (its interceptors reshape every refusal) and the real r4 hooks.
import React from "react";
import PropTypes from "prop-types";
import { AxiosError } from "axios";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  configure,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { useRunPaths } from "src/api/develop/r4";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { buildFlowData } from "src/sections/projects/LLMTracing/GraphSection/AgentGraph";
import { RunCatalogContext } from "../../matrix/runCatalog";
import PathsView from "../PathsView";
import { pathsGraphData } from "../PathsGraph";
import { pathsOverlay } from "../PathsCompare";
import {
  errorBody,
  OTHER_PROMPT_RUN,
  PROMPT_RUN,
  TRACELESS_RUN,
  UNKNOWN_ADDRESS,
} from "./runPathsAnswers";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Viewer" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The first answer waits for the API contract, a large module.
configure({ asyncUtilTimeout: 10_000 });

// The fields of a row of GET /model-hub/datasets/<id>/runs/ the page reads.
const run = (run_id, ordinal, name) => ({
  run_id,
  ordinal,
  label: `#${ordinal}`,
  name,
  status: "completed",
  task_kind: "prompt",
});
const RUNS = [
  run(OTHER_PROMPT_RUN.run_id, 14, "Describe v2-gpt-4o"),
  run(PROMPT_RUN.run_id, 13, "Describe v1-gpt-4o"),
  run(TRACELESS_RUN.run_id, 12, "Plain bot"),
];
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: RUNS }, held: false }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: { results: RUNS, pinned_run_id: null } }),
}));

const DATASET = "5815e471-93af-4083-95b3-ba9e8255dbea";
let answers;
let asked;
let adapter;
let client;

const ok = (result) => ({ status: 200, data: { status: true, result } });
const REFUSED = {
  status: 503,
  data: errorBody(
    "service_unavailable",
    "Paths are temporarily unavailable. Please retry.",
  ),
};

beforeEach(() => {
  // The page keeps the chosen row in view; jsdom has no such method.
  Element.prototype.scrollIntoView ??= () => {};
  vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");
  asked = [];
  answers = Object.fromEntries(
    [PROMPT_RUN, OTHER_PROMPT_RUN, TRACELESS_RUN].map((r) => [r.run_id, ok(r)]),
  );
  adapter = axios.defaults.adapter;
  axios.defaults.adapter = async (config) => {
    const path = String(config.url);
    const id = path.match(/\/r4\/runs\/([^/]+)\/paths\/$/)?.[1];
    if (id) asked.push(id);
    const { status, data } = (id && answers[id]) || {
      status: 404,
      data: errorBody("not_found", "Not found"),
    };
    const response = { status, data, headers: {}, config };
    if (status < 400) return response;
    throw new AxiosError("refused", "ERR", config, null, response);
  };
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});
afterEach(() => {
  cleanup();
  client.clear();
  axios.defaults.adapter = adapter;
  setLaunchOverrideForTest(null);
  vi.unstubAllEnvs();
});

function Providers({ route, children }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[route]}>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}
Providers.propTypes = { route: PropTypes.string, children: PropTypes.node };
function Where() {
  const { pathname, search } = useLocation();
  return <output data-testid="where">{`${pathname}${search}`}</output>;
}

const show = (shown, { mode = "table", more = "", ...props } = {}) => {
  const ids = shown.map((r) => r.run_id);
  return render(
    <Providers route={`/paths?prun=${ids[0]}&pmode=${mode}${more}`}>
      <PathsView
        datasetId={DATASET}
        runIds={ids}
        baselineId={ids[1] ?? null}
        {...props}
      />
      <Where />
    </Providers>,
  );
};

// A run of many steps in the answer's shape.
const step = (name) => ({ name, repeat: 1 });
const path = (names, attempts, failed, total) => ({
  ...PROMPT_RUN.paths[0],
  id: names.join(" → "),
  steps: names.map(step),
  attempts,
  failed,
  share: attempts / total,
  fail_share: failed / attempts,
});

describe("Paths is on", () => {
  it("in the build customers get: no claim, guard or missing address holds it", async () => {
    setLaunchOverrideForTest({ launch: true, showUnreleased: false });
    const url = endpoints.develop.r4.runPaths(PROMPT_RUN.run_id);
    expect(url).toBe(`/model-hub/r4/runs/${PROMPT_RUN.run_id}/paths/`);
    expect(absentTemplateOf(url)).toBeNull();
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    await screen.findByTestId("paths-step-compare");
    expect(asked).toEqual([PROMPT_RUN.run_id, OTHER_PROMPT_RUN.run_id]);
    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
  });

  it("names runs, steps and evaluators, and lets a Viewer read but not fix", async () => {
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    const steps = await screen.findByTestId("paths-step-compare");
    expect(screen.getByTestId("paths-run")).toHaveTextContent(
      "#13 Describe v1-gpt-4o",
    );
    expect(screen.getByTestId("path-sentence")).toHaveTextContent(
      "#13: Every try takes the same path: gpt-4o.",
    );
    expect(within(steps).getByText("✕ Short answer 4 → 1")).toBeVisible();
    // The server sends 0 for a time that was not recorded.
    expect(steps).not.toHaveTextContent("0 ms");
    expect(screen.getByTestId("fix-this-path")).toBeDisabled();
    expect(screen.getByTestId("paths-view").textContent).not.toMatch(
      /[\da-f]{8}-[\da-f]{4}-|__end__/,
    );
  });

  it("draws the answer, alone and against a second run", () => {
    const flow = buildFlowData(pathsGraphData(PROMPT_RUN), "TB");
    expect(flow.nodes.map((n) => n.data.name)).toEqual([
      "Start",
      "gpt-4o",
      "End",
    ]);
    const both = pathsOverlay(PROMPT_RUN, OTHER_PROMPT_RUN, { colors: {} });
    expect(buildFlowData(both, "TB").nodes).toHaveLength(3);
  });

  it("opens the first example of the path side by side", async () => {
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Open 3 examples side by side",
      }),
    );
    const where = new URL(screen.getByTestId("where").textContent, "http://x");
    expect(where.pathname).toBe(`/dashboard/develop/${DATASET}/compare/tasks`);
    expect(where.searchParams.get("runs")).toBe(
      `${PROMPT_RUN.run_id},${OTHER_PROMPT_RUN.run_id}`,
    );
    expect(where.searchParams.get("row")).toBe(
      PROMPT_RUN.paths[0].example_rows[0],
    );
  });

  it("opens the example of one run in its results, where its trace is linked", async () => {
    show([PROMPT_RUN], { experimentId: "exp-1" });
    fireEvent.click(
      (await screen.findAllByRole("button", { name: "Open an example" }))[0],
    );
    const where = new URL(screen.getByTestId("where").textContent, "http://x");
    expect(where.pathname).toBe("/dashboard/develop/experiment/exp-1/data");
    expect(where.searchParams.get("baseline")).toBe(PROMPT_RUN.run_id);
    expect(where.searchParams.get("row")).toBe(
      PROMPT_RUN.paths[0].example_rows[0],
    );
  });

  it("keeps the paths when the End row is chosen, and calls it End", async () => {
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    const rows = await screen.findAllByTestId("step-compare-row");
    fireEvent.click(rows.find((r) => r.dataset.step === "__end__"));
    expect(screen.getByText("Through End")).toBeVisible();
    expect(screen.queryByText("No path goes through this step.")).toBeNull();
  });
});

describe("Paths without every trace", () => {
  it("says why a run without traces has no paths", async () => {
    show([TRACELESS_RUN]);
    expect(await screen.findByText("#12 has no paths")).toBeVisible();
    expect(
      screen.getByText(
        "None of the 4 scored tries of this run has a trace that can be read, so there are no paths.",
      ),
    ).toBeVisible();
    expect(document.body.textContent).not.toMatch(/Paths will/);
  });

  // `scored` counts pass/fail verdicts: a run of choices or scores only has 0.
  it("does not blame the traces of a run without a pass/fail result", async () => {
    answers[TRACELESS_RUN.run_id] = ok({ ...TRACELESS_RUN, scored: 0 });
    show([TRACELESS_RUN]);
    expect(
      await screen.findByText(
        "No try of this run has a pass/fail result, so there are no paths.",
      ),
    ).toBeVisible();
  });

  it("counts the scored tries it leaves out", async () => {
    answers[PROMPT_RUN.run_id] = ok({ ...PROMPT_RUN, scored: 1204 });
    show([PROMPT_RUN]);
    expect(await screen.findByTestId("paths-note")).toHaveTextContent(
      "#13: 1,200 of 1,204 scored tries left out, their trace can't be read.",
    );
  });

  it("compares nothing with a run that has no paths", async () => {
    show([PROMPT_RUN, TRACELESS_RUN]);
    expect(await screen.findByTestId("paths-note")).toHaveTextContent(
      "Nothing is compared. None of the 4 scored tries of #12 has a trace that can be read, so there are no paths.",
    );
    expect(screen.queryByTestId("paths-step-compare")).toBeNull();
    expect(screen.queryByText(/^Only in/)).toBeNull();
    expect(screen.getByTestId("path-sentence")).not.toHaveTextContent("never");
  });

  it("says why the scores of runs with other set-ups are not compared", async () => {
    // As the experiment's records say it: a fix run on 2 of the 4 rows.
    const record = (paths, tries, group) => ({
      ...RUNS.find((r) => r.run_id === paths.run_id),
      comparison_group: group,
      dataset_version: { id: "v1", content_hash: "hash" },
      progress: { total: tries, trial_total: tries },
    });
    const ids = [OTHER_PROMPT_RUN.run_id, PROMPT_RUN.run_id];
    const page = (tries) => (
      <Providers route="/paths?pmode=table">
        <RunCatalogContext.Provider
          value={[
            record(OTHER_PROMPT_RUN, tries, tries === 4 ? "a" : "b"),
            record(PROMPT_RUN, 4, "a"),
          ]}
        >
          <PathsView datasetId={DATASET} runIds={ids} baselineId={ids[1]} />
        </RunCatalogContext.Provider>
      </Providers>
    );
    const { unmount } = render(page(2));
    expect(await screen.findByTestId("paths-note")).toHaveTextContent(
      "Scores aren't compared across all of these runs. #14 and #13 can't be compared together: each uses a different dataset version, trial plan or evaluators.",
    );
    unmount();
    render(page(4));
    await screen.findByTestId("paths-step-compare");
    expect(screen.queryByTestId("paths-note")).toBeNull();
  });

  it("waits while the runs are read", () => {
    show([], { runsLoading: true });
    expect(screen.getByTestId("paths-loading")).toBeInTheDocument();
    expect(screen.queryByText("No runs to show paths for")).toBeNull();
  });
});

describe("Paths when the server refuses", () => {
  it("a 503 offers another try, once per read, and recovers", async () => {
    answers[PROMPT_RUN.run_id] = REFUSED;
    show([PROMPT_RUN]);
    const alert = await screen.findByTestId("error-state");
    expect(alert).toHaveTextContent("Couldn't load this run's paths.");
    expect(alert).toHaveTextContent(REFUSED.data.message);
    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
    expect(asked).toHaveLength(1);
    answers[PROMPT_RUN.run_id] = ok(PROMPT_RUN);
    fireEvent.click(within(alert).getByRole("button", { name: /Retry/ }));
    expect(await screen.findByTestId("path-sentence")).toBeVisible();
  });

  it("a 503 of the second run keeps the first and says so", async () => {
    answers[OTHER_PROMPT_RUN.run_id] = REFUSED;
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Couldn't load the paths of #14, so nothing is compared.",
    );
    expect(screen.getByTestId("path-sentence")).toBeVisible();
    answers[OTHER_PROMPT_RUN.run_id] = ok(OTHER_PROMPT_RUN);
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await screen.findByTestId("paths-step-compare");
  });

  it("its own 404 is about the run, not about the release", async () => {
    answers[PROMPT_RUN.run_id] = {
      status: 404,
      data: errorBody("not_found", "Run not found"),
    };
    show([PROMPT_RUN]);
    expect(await screen.findByTestId("error-state")).toHaveTextContent(
      "Run not found",
    );
    expect(screen.queryByTestId("paths-not-in-release")).toBeNull();
  });

  it("an older server that does not know the address: not in this release", async () => {
    vi.unstubAllEnvs();
    answers[PROMPT_RUN.run_id] = { status: 404, data: UNKNOWN_ADDRESS };
    show([PROMPT_RUN]);
    expect(await screen.findByTestId("paths-not-in-release")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open Matrix" })).toBeVisible();
  });

  it("never shows one run's paths under another run's name", async () => {
    const { result, rerender } = renderHook(({ id }) => useRunPaths(id), {
      initialProps: { id: PROMPT_RUN.run_id },
      wrapper: ({ children }) => <Providers route="/">{children}</Providers>,
    });
    await waitFor(() =>
      expect(result.current.data?.run_id).toBe(PROMPT_RUN.run_id),
    );
    rerender({ id: OTHER_PROMPT_RUN.run_id });
    expect(result.current.data).toBeUndefined();
    await waitFor(() =>
      expect(result.current.data?.run_id).toBe(OTHER_PROMPT_RUN.run_id),
    );
  });
});

describe("Paths of runs that go many ways", () => {
  it("lists at most 200 of thousands of paths and draws no huge graph", async () => {
    const total = 5000;
    const names = Array.from({ length: total }, (_, i) => `call-${i}`);
    answers[PROMPT_RUN.run_id] = ok({
      ...PROMPT_RUN,
      scored: total,
      attempts: total,
      paths: names.map((n) => path([n], 1, 0, total)),
      graph: {
        ...PROMPT_RUN.graph,
        nodes: names.map((n) => ({
          ...PROMPT_RUN.graph.nodes[1],
          id: n,
          name: n,
        })),
      },
    });
    show([PROMPT_RUN], { mode: "graph" });
    expect(
      await screen.findByText(
        "More than 200 different steps are too many to draw. Choose Table to see the paths.",
      ),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Show 200 of 5,000 paths" }),
    );
    expect(document.querySelectorAll("[data-row-index]")).toHaveLength(200);
    expect(screen.getByText("First 200 of 5,000 paths")).toBeVisible();
  }, 30_000);

  it("shortens a long path in the sentence only", async () => {
    const names = Array.from({ length: 40 }, (_, i) => `s${i + 1}`);
    answers[PROMPT_RUN.run_id] = ok({
      ...PROMPT_RUN,
      paths: [path(names, 4, 0, 4)],
    });
    show([PROMPT_RUN]);
    expect(await screen.findByTestId("path-sentence")).toHaveTextContent(
      "#13: Every try takes the same path: s1 → s2 → s3 → s4 → s5 → s6 → … 31 more steps … → s38 → s39 → s40.",
    );
    expect(screen.getByTestId("paths-table")).toHaveTextContent("s20");
  });

  it("filters to failing paths of either run and says who takes a path", async () => {
    answers[PROMPT_RUN.run_id] = ok({
      ...PROMPT_RUN,
      failed: 0,
      paths: [path(["plan"], 2, 0, 4), path(["search"], 2, 0, 4)],
    });
    answers[OTHER_PROMPT_RUN.run_id] = ok({
      ...OTHER_PROMPT_RUN,
      failed: 2,
      paths: [path(["plan"], 2, 2, 4), path(["reply"], 2, 0, 4)],
    });
    show([PROMPT_RUN, OTHER_PROMPT_RUN]);
    expect(await screen.findByText("Only in #13")).toBeVisible();
    expect(screen.getByText("Only in #14")).toBeVisible();
    fireEvent.click(screen.getByText("Filter"));
    expect(document.querySelectorAll("[data-row-index]")).toHaveLength(1);
    expect(screen.getByTestId("paths-table")).toHaveTextContent("plan");
  });
});
