// Try on one row runs a prompt card once on one row through the dataset's
// quick-tests route: one POST answers 202 {run_id, experiment_id}; the panel
// then reads that run by id (the run detail read) until the run is over,
// reads the attempt from R3 (that run, baseline none, the row in full) and
// shows its output, evals and trace. It needs no scratch experiment; other
// config kinds are not served yet and say so.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import TryOnOneRow from "../TryOnOneRow";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { cardRunConfig } from "../tryOnOneRowModel";

// The quick-tests route is not in the generated contract yet (the real
// apiPath throws for it); only the transport and endpoint helpers change.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      r2: {
        iterate: (experimentId) =>
          `/model-hub/experiments/v2/${experimentId}/runs/`,
        quickTests: (datasetId) =>
          `/model-hub/datasets/${datasetId}/quick-tests/`,
      },
      datasetRuns: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/runs/`,
        results: (datasetId) => `/model-hub/datasets/${datasetId}/results/`,
        run: (runId) => `/model-hub/experiment-runs/${runId}/`,
      },
    },
  },
}));
const { dataset } = vi.hoisted(() => ({ dataset: { current: null } }));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({
    kind: "rows",
    dataset: dataset.current,
    isLoading: false,
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// Tooltip titles render as text so a disabled reason can be read.
vi.mock("src/components/tooltip", () => ({
  default: ({ title, show = true, children }) => (
    <>
      {children}
      {show && typeof title === "string" && title ? (
        <span data-testid="tooltip-title">{title}</span>
      ) : null}
    </>
  ),
}));
vi.mock("src/sections/common/Trace/TrajectoryPair", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: ({ traceId, open }) =>
    open ? <div data-testid="full-trace">{traceId}</div> : null,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const ROW_A = "55555555-5555-4555-8555-555555555555";
const ROW_B = "66666666-6666-4666-8666-666666666666";
const VERSION = "77777777-7777-4777-8777-777777777777";
const RUN = "99999999-9999-4999-8999-999999999999";
const EXPERIMENT = "88888888-8888-4888-8888-888888888888";
const RUNS_URL = `/model-hub/datasets/${DATASET}/runs/`;
const RUN_URL = `/model-hub/experiment-runs/${RUN}/`;
const RESULTS_URL = `/model-hub/datasets/${DATASET}/results/`;
const QUICK_URL = `/model-hub/datasets/${DATASET}/quick-tests/`;
const OUTPUT = "Your refund was sent to the original payment method.";
const NOT_TRY = "Only prompt, agent and HTTP experiments can try one row yet";

const PROMPT_CONFIG = cardRunConfig({
  targetType: "prompt",
  promptId: "p1",
  name: "Support reply",
  promptVersion: VERSION,
  versionLabel: "V3",
  model: [{ value: "gpt-4o-mini" }],
  modelParams: { "gpt-4o-mini": { temperature: 0.2, maxTokens: 256 } },
});
const ROWS = [
  { row_id: ROW_A, order: 0 },
  { row_id: ROW_B, order: 1 },
];
const FORM = { datasetId: DATASET, rows: ROWS, columns: [], sampleRow: null };

const METRICS = [
  { key: "eval:polite_reply", name: "Polite reply", type: "eval" },
];
const SUMMARY = { metrics: METRICS, runs: [{ run_id: RUN }] };
const FULL_CELL = {
  status: "completed",
  output: OUTPUT,
  scores: {},
  error: null,
  trials_detail: [
    {
      trial_number: 1,
      status: "completed",
      output: OUTPUT,
      error: null,
      scores: {
        "eval:polite_reply": {
          value: 1,
          status: "completed",
          passed: true,
          explanation: "Polite and brief",
        },
      },
      cost_usd: 0.0012,
      wall_ms: 840,
      trace_id: "trace-1",
    },
  ],
  trace_ids: ["trace-1"],
  trace_summary: [{ status: "completed", trial_number: 1, carried: false }],
  cost_usd: 0.0012,
  latency_ms: 840,
};
// The paged grid strips the trial detail and cuts the output.
const GRID_CELL = {
  ...FULL_CELL,
  output: "Your refund was",
  trials_detail: [
    { trial_number: 1, status: "completed", trace_id: "trace-1" },
  ],
};
const page = (rows) => ({
  rows,
  example_ids: rows.map((r) => r.example_id),
  total: rows.length,
  pagination: { page: 0, page_size: 1, has_more: false, next: null },
  scope: { complete: true },
  summary: SUMMARY,
});
const ok = (result) => ({ status: 200, data: { status: true, result } });
// The run detail read: the run's header with its status and item counts.
const runHeader = (status) => ({
  id: RUN,
  experiment_id: EXPERIMENT,
  status: status.toLowerCase(),
  item_counts: {
    pending: 0,
    running: 0,
    completed: status === "Completed" ? 1 : 0,
    failed: 0,
    skipped: 0,
    not_started: 0,
  },
});

let client;
let events;
let statuses;
let r1Calls;

const tick = async (ms = 1) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
};
const view = (props = {}) =>
  render(
    <QueryClientProvider client={client}>
      <ExperimentFormContext.Provider value={FORM}>
        <TryOnOneRow
          datasetId={DATASET}
          config={PROMPT_CONFIG}
          kind="prompt"
          hasEvals
          {...props}
        />
      </ExperimentFormContext.Provider>
    </QueryClientProvider>,
  );
const tryButton = () => screen.getByRole("button", { name: /Try on one row/ });
const shown = (text) =>
  screen.queryAllByText((_, el) => el?.textContent === text).length > 0;

beforeEach(() => {
  vi.useFakeTimers();
  dataset.current = { datasetId: DATASET, name: "Support", kind: "rows" };
  events = [];
  statuses = ["Queued", "Running", "Completed"];
  r1Calls = [];
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  axios.post.mockReset();
  axios.get.mockReset();
  axios.post.mockImplementation(async (url) => {
    events.push(`post ${url}`);
    return {
      status: 202,
      data: {
        status: true,
        result: { run_id: RUN, experiment_id: EXPERIMENT },
      },
    };
  });
  axios.get.mockImplementation(async (url, config = {}) => {
    const params = config.params ?? {};
    if (url === RUN_URL) {
      const status = statuses[Math.min(r1Calls.length, statuses.length - 1)];
      r1Calls.push(params);
      events.push(`R1 ${status}`);
      return ok(runHeader(status));
    }
    if (url === RESULTS_URL) {
      events.push(`R3 ${params.example_id ? "row" : "grid"}`);
      return ok(
        page([
          {
            example_id: "ex-1",
            results: { [RUN]: params.example_id ? FULL_CELL : GRID_CELL },
          },
        ]),
      );
    }
    throw new Error(`unexpected GET ${url}`);
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
});

describe("TryOnOneRow runs a prompt card through the quick-tests route", () => {
  it("posts once, polls the run until it is over, then shows the attempt", async () => {
    view();
    expect(tryButton().disabled).toBe(false);
    fireEvent.click(tryButton());
    await tick(10);

    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(QUICK_URL);
    expect(body).toEqual({
      row_id: ROW_A,
      trials: 1,
      config: {
        kind: "prompt",
        prompt_version_id: VERSION,
        model: {
          id: "gpt-4o-mini",
          params: { temperature: 0.2, max_tokens: 256 },
        },
      },
    });

    for (let i = 0; i < 30 && !screen.queryByTestId("try-result"); i += 1)
      await tick(500);

    expect(screen.getByTestId("try-result")).toBeTruthy();
    // The run by id, polled until its outcome is over; never the runs list.
    expect(r1Calls.length).toBeGreaterThanOrEqual(3);
    expect(axios.get.mock.calls.some(([url]) => url === RUNS_URL)).toBe(false);
    const firstR3 = events.findIndex((e) => e.startsWith("R3"));
    expect(firstR3).toBeGreaterThan(events.indexOf("R1 Completed"));
    expect(events.slice(0, firstR3)).not.toContain("R3 grid");
    // R3: that run alone (no pinned baseline), then the row in full.
    const r3 = axios.get.mock.calls
      .filter(([u]) => u === RESULTS_URL)
      .map(([, c]) => c?.params ?? {});
    r3.forEach((params) => {
      expect(String(params.runs)).toBe(RUN);
      expect(params.baseline).toBe("none");
    });
    const full = r3.find((params) => params.example_id === "ex-1");
    expect(full).toBeTruthy();
    expect(String(full.full)).toBe("true");

    expect(screen.getAllByText(OUTPUT).length).toBeGreaterThan(0);
    expect(shown("polite_reply ✓")).toBe(true);
    const open = screen.getByRole("button", { name: /Open full trace/ });
    expect(open.disabled).toBe(false);
    fireEvent.click(open);
    expect(screen.getByTestId("full-trace").textContent).toBe("trace-1");

    // Over: no more polling, and still one POST.
    const polled = r1Calls.length;
    await tick(5000);
    expect(r1Calls.length).toBe(polled);
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("finds its run on a dataset with more than 500 runs, without reading the list", async () => {
    // The runs list would hold only a page of them; the run is read by id.
    const reads = [];
    const base = axios.get.getMockImplementation();
    axios.get.mockImplementation(async (url, config) => {
      reads.push(url);
      if (url === RUNS_URL)
        return ok({
          count: 600,
          results: Array.from({ length: 500 }, (_, i) => ({
            run_id: `other-${i}`,
            status: "Completed",
          })),
          has_more: true,
          next: null,
          offset: 0,
          limit: 500,
        });
      return base(url, config);
    });
    view();
    fireEvent.click(tryButton());
    await tick(10);
    for (let i = 0; i < 30 && !screen.queryByTestId("try-result"); i += 1)
      await tick(500);
    expect(screen.getByTestId("try-result")).toBeTruthy();
    expect(reads).toContain(RUN_URL);
    expect(reads).not.toContain(RUNS_URL);
  });

  it("stops polling when the try is cancelled", async () => {
    statuses = ["Running"];
    view();
    fireEvent.click(tryButton());
    await tick(10);
    expect(axios.post).toHaveBeenCalledTimes(1);
    await tick(2500);
    expect(r1Calls.length).toBeGreaterThanOrEqual(1);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await tick(10);
    const polled = r1Calls.length;
    await tick(5000);
    expect(r1Calls.length).toBe(polled);
    expect(events.some((e) => e.startsWith("R3"))).toBe(false);
    expect(screen.queryByTestId("try-result")).toBeNull();
  });

  it("stops with a plain error when the run never shows up", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url === RUN_URL) {
        r1Calls.push({});
        throw { statusCode: 404, message: "Experiment run not found" };
      }
      throw new Error(`unexpected GET ${url}`);
    });
    view();
    fireEvent.click(tryButton());
    await tick(10);
    await tick(60000);
    expect(screen.queryByText(/took too long/)).toBeNull();
    await tick(62000);
    expect(
      shown("Couldn't run this row: This try took too long and was stopped."),
    ).toBe(true);
    const polled = r1Calls.length;
    await tick(10000);
    expect(r1Calls.length).toBe(polled);
  });

  it("stops polling when the panel unmounts", async () => {
    statuses = ["Running"];
    const { unmount } = view();
    fireEvent.click(tryButton());
    await tick(2500);
    expect(r1Calls.length).toBeGreaterThanOrEqual(1);
    unmount();
    const polled = r1Calls.length;
    await tick(5000);
    expect(r1Calls.length).toBe(polled);
  });
});

describe("TryOnOneRow runs agent and HTTP cards through the quick-tests route", () => {
  it.each([
    [
      "agent",
      {
        kind: "agent",
        agent: { graph_id: "g1", name: "Router", version_id: "v1" },
        variable_mapping: { query: "c1" },
        trials: 1,
      },
      { kind: "agent", agent_id: "g1", agent_version: "v1" },
    ],
    [
      "http",
      {
        kind: "http",
        http: { url: "https://bot.acme.test/answer", method: "POST" },
        variable_mapping: { question: "c1" },
        trials: 1,
      },
      {
        kind: "http",
        http: { url: "https://bot.acme.test/answer", method: "POST" },
        variable_mapping: { question: "c1" },
      },
    ],
  ])("posts the %s card once", async (kind, config, sent) => {
    view({ kind, config });
    expect(tryButton().disabled).toBe(false);
    expect(screen.queryByText(NOT_TRY)).toBeNull();
    fireEvent.click(tryButton());
    await tick(10);
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(QUICK_URL);
    expect(body).toEqual({ row_id: ROW_A, trials: 1, config: sent });
  });

  it("asks for the endpoint URL before an HTTP card can try", () => {
    view({ kind: "http", config: null });
    expect(tryButton().disabled).toBe(true);
    expect(
      screen.getAllByText("Enter the endpoint URL first").length,
    ).toBeGreaterThan(0);
  });
});

describe("TryOnOneRow says why it cannot try", () => {
  it("harness cards cannot try one row yet", () => {
    view({
      kind: "harness",
      config: {
        kind: "harness",
        harness: { name: "Shell", model: "m" },
        trials: 1,
      },
    });
    expect(tryButton().disabled).toBe(true);
    expect(screen.getAllByText(NOT_TRY).length).toBeGreaterThan(0);
  });

  it("is ready for a prompt card on a dataset with no scratch experiment", () => {
    dataset.current = { datasetId: DATASET, name: "Support", kind: "rows" };
    view();
    expect(tryButton().disabled).toBe(false);
    expect(screen.queryByText(NOT_TRY)).toBeNull();
    expect(screen.queryByText("Not available on this dataset")).toBeNull();
  });

  it("still says the dataset has no rows", () => {
    render(
      <QueryClientProvider client={client}>
        <ExperimentFormContext.Provider value={{ ...FORM, rows: [] }}>
          <TryOnOneRow
            datasetId={DATASET}
            config={PROMPT_CONFIG}
            kind="prompt"
          />
        </ExperimentFormContext.Provider>
      </QueryClientProvider>,
    );
    expect(tryButton().disabled).toBe(true);
    expect(
      screen.getAllByText(/^This dataset( version)? has no rows$/).length,
    ).toBeGreaterThan(0);
  });

  it("still shows the card's own blocker first", () => {
    view({ blocked: { reason: "Pick a model" } });
    expect(tryButton().disabled).toBe(true);
    expect(screen.getAllByText("Pick a model").length).toBeGreaterThan(0);
  });
});

describe("TryOnOneRow hides itself when the quick-tests endpoint is absent", () => {
  it("renders nothing when isDevelopEndpointOffered returns false", async () => {
    const gate = await import(
      "src/sections/develop-detail/DataTab/dataAccessGate"
    );
    const spy = vi.spyOn(gate, "isDevelopEndpointOffered").mockReturnValue(false);
    try {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const { container } = render(
        <QueryClientProvider client={client}>
          <TryOnOneRow
            datasetId="ds-1"
            config={{ kind: "prompt", promptId: "p-1" }}
            kind="prompt"
          />
        </QueryClientProvider>,
      );
      expect(container.innerHTML).toBe("");
    } finally {
      spy.mockRestore();
    }
  });
});
