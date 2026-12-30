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

// Only the transport is replaced: every address comes from the real endpoint
// table, so a route it does not hold fails here as it does in the app. An
// endpoint invented here once hid that the app had none for the run read, and
// every try failed.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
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

const EXAMPLE = "22222222-2222-4222-8222-222222222222";
const TRACE = "33333333-3333-4333-8333-333333333333";
const RESULT = "44444444-4444-4444-8444-444444444444";
const AGENT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const AGENT_VERSION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const COLUMN = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

// What the run recorded for the row, by card kind (futureagi/model_hub:
// native_run_recording.record_attempt and http_run_recording). A quick test's
// host experiment has no evaluator, so nothing is scored.
const PROMPT_ITEM = {
  status: "completed",
  output: OUTPUT,
  error: null,
  cost: 0.0012,
  latency_ms: 840,
  trace_id: TRACE,
};
// An agent run stores its output ports, and no cost or time of its own.
const AGENT_ITEM = {
  ...PROMPT_ITEM,
  output: { response: OUTPUT },
  cost: null,
  latency_ms: null,
};
// An endpoint that returns no trace id of its own.
const HTTP_ITEM = { ...PROMPT_ITEM, cost: null, trace_id: null };

// results_grid.trial_record and result_cell.
const fullCell = (item) => {
  const trial = {
    trial_number: 1,
    status: item.status === "failed" ? "error" : item.status,
    output: item.output,
    error: item.error,
    scores: {},
    cost_usd: item.cost,
    wall_ms: item.latency_ms,
    cost: item.cost,
    latency_ms: item.latency_ms,
    trace_id: item.trace_id,
    result_id: RESULT,
    carried: false,
    availability: null,
  };
  return {
    status: trial.status,
    output: trial.output,
    scores: {},
    error: null,
    output_trial_number: 1,
    result_id: RESULT,
    trials: 1,
    trials_detail: [trial],
    trace_ids: [trial.trace_id],
    trace_summary: [{ status: trial.status, trial_number: 1, carried: false }],
    cost_usd: item.cost,
    cost: item.cost,
    latency_ms: item.latency_ms,
    carried: false,
  };
};
// The paged grid strips the trial detail and bounds the output (grid_results).
const gridCell = (item) => ({
  ...fullCell(item),
  output_truncated: false,
  output_bytes: item.output == null ? 0 : JSON.stringify(item.output).length,
  trials_detail: [
    {
      trial_number: 1,
      status: fullCell(item).status,
      trace_id: item.trace_id,
    },
  ],
});
// results_grid.build_rows, summary and response_parts.
const page = (cell) => ({
  total: 1,
  rows: [
    {
      example_id: EXAMPLE,
      row_id: ROW_A,
      legacy_row_id: ROW_A,
      row_order: 0,
      row_label: "1",
      inputs: { question: "Where is my refund?" },
      expected: { value: null },
      values: { question: "Where is my refund?" },
      metadata: {},
      group_values: {},
      results: { [RUN]: cell },
    },
  ],
  summary: {
    runs: [{ run_id: RUN, listed: false }],
    metrics: [],
    human_metrics: [],
    system_metrics: [],
    aggregates: {},
    examples_total: 1,
    examples_in_view: 1,
    metadata_keys: [],
    metadata_values: {},
    baseline_run_id: null,
    show_counts: null,
    custom_columns: [],
  },
  vs_baseline: null,
  pagination: { page: 0, page_size: 1, total: 1, has_more: false, next: null },
  scope: { population: 1, complete: true, selection_id: "s1" },
});
const ok = (result) => ({ status: 200, data: { status: true, result } });
// The run detail read (ExperimentRunReadSerializer).
const TASK_KIND = { prompt: "prompt", agent: "graph", http: "external" };
const runHeader = (status, kind = "prompt") => {
  const over = ["Completed", "Failed"].includes(status);
  return {
    id: RUN,
    ordinal: 7,
    label: "#7",
    app_url: null,
    dataset_id: DATASET,
    dataset_version_id: VERSION,
    experiment_id: EXPERIMENT,
    task_kind: TASK_KIND[kind],
    status: status.toLowerCase(),
    expected_items: [{ example_id: EXAMPLE, trial_number: 1 }],
    evaluator_bindings: [],
    model_config: {},
    metadata: {},
    started_at: null,
    completed_at: over ? "2026-01-01T00:00:02Z" : null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    plan_size: 1,
    item_counts: {
      pending: 0,
      running: status === "Running" ? 1 : 0,
      completed: status === "Completed" ? 1 : 0,
      failed: status === "Failed" ? 1 : 0,
      skipped: 0,
      not_started: status === "Queued" ? 1 : 0,
    },
    summary: {
      passed: status === "Completed" ? 1 : 0,
      total: over ? 1 : 0,
      pass_rate: over ? Number(status === "Completed") : null,
      median_latency_ms: null,
    },
  };
};

let client;
let events;
let statuses;
let r1Calls;
let recorded;
let runKind;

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
  recorded = PROMPT_ITEM;
  runKind = "prompt";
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
      return ok(runHeader(status, runKind));
    }
    if (url === RESULTS_URL) {
      events.push(`R3 ${params.example_id ? "row" : "grid"}`);
      const cell = params.example_id ? fullCell(recorded) : gridCell(recorded);
      return ok(page(cell));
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
    const full = r3.find((params) => params.example_id === EXAMPLE);
    expect(full).toBeTruthy();
    expect(String(full.full)).toBe("true");

    expect(screen.getAllByText(OUTPUT).length).toBeGreaterThan(0);
    // The run scored nothing, so no eval is shown, not even with evals picked.
    expect(screen.queryByText("Evals")).toBeNull();
    const open = screen.getByRole("button", { name: /Open full trace/ });
    expect(open.disabled).toBe(false);
    fireEvent.click(open);
    expect(screen.getByTestId("full-trace").textContent).toBe(TRACE);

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
    expect(screen.queryByText(/No result after 2 minutes/)).toBeNull();
    await tick(62000);
    expect(
      shown(
        "Couldn't run this row: No result after 2 minutes. This try may still be running.",
      ),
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

const AGENT_CONFIG = {
  kind: "agent",
  agent: { graph_id: AGENT, name: "Router", version_id: AGENT_VERSION },
  variable_mapping: { query: COLUMN },
  trials: 1,
};
const HTTP_CONFIG = {
  kind: "http",
  http: { url: "https://bot.acme.test/answer", method: "POST" },
  variable_mapping: { question: COLUMN },
  trials: 1,
};
const tryUntil = async (testid) => {
  fireEvent.click(tryButton());
  await tick(10);
  for (let i = 0; i < 30 && !screen.queryByTestId(testid); i += 1)
    await tick(500);
};

describe("TryOnOneRow shows what an agent or HTTP run recorded", () => {
  it("shows an agent's one output port as its text, with no claim about its tools", async () => {
    // The reply says it acted; the read counts no tool calls, so the panel
    // cannot say that none was made.
    const said = "Your order was cancelled and refunded.";
    recorded = { ...AGENT_ITEM, output: { response: said } };
    runKind = "agent";
    view({ kind: "agent", config: AGENT_CONFIG });
    await tryUntil("try-result");

    expect(screen.getAllByText(said).length).toBeGreaterThan(0);
    expect(screen.queryByText(/\[object Object\]/)).toBeNull();
    expect(screen.queryByTestId("try-unbacked-claim")).toBeNull();
    // Cost and time the run did not record are not shown as zero.
    expect(shown("— · — · not saved")).toBe(true);
  });

  it("shows an endpoint's reply, and no trace to open when it returned none", async () => {
    recorded = HTTP_ITEM;
    runKind = "http";
    view({ kind: "http", config: HTTP_CONFIG });
    await tryUntil("try-result");

    expect(screen.getAllByText(OUTPUT).length).toBeGreaterThan(0);
    expect(
      screen.getByRole("button", { name: /Open full trace/ }).disabled,
    ).toBe(true);
  });

  it("says why an endpoint's row failed", async () => {
    // http_experiment_source._error.
    const message =
      "Output path was not found. Check the response mapping and retry.";
    recorded = {
      ...HTTP_ITEM,
      status: "failed",
      output: null,
      error: { code: "output_path", message, retryable: false },
    };
    runKind = "http";
    statuses = ["Queued", "Failed"];
    view({ kind: "http", config: HTTP_CONFIG });
    await tryUntil("try-result");

    expect(screen.queryByTestId("try-result")).toBeNull();
    expect(shown(`Couldn't run this row: ${message}`)).toBe(true);
  });
});

describe("TryOnOneRow runs agent and HTTP cards through the quick-tests route", () => {
  it.each([
    [
      "agent",
      AGENT_CONFIG,
      { kind: "agent", agent_id: AGENT, agent_version: AGENT_VERSION },
    ],
    [
      "http",
      HTTP_CONFIG,
      {
        kind: "http",
        http: { url: "https://bot.acme.test/answer", method: "POST" },
        variable_mapping: { question: COLUMN },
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
