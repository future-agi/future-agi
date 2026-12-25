import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ProjectAutomationRules from "../project-automation-rules";

const {
  get,
  post,
  patch,
  delete: remove,
} = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
// The app's own endpoint table; only the requests are stubbed.
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get, post, patch, delete: remove },
}));
vi.mock(
  "src/api/annotation-queues/annotation-queues",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useAnnotationQueuesList: () => ({
      data: { results: [{ id: "queue", name: "Triage", mode: "item" }] },
    }),
  }),
);
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/annotations/queues/view/create-rule-dialog", () => ({
  RuleFilterSection: () => <div>Canonical Observe filters</div>,
}));
vi.mock("src/sections/annotations/queues/view/rule-destination-fields", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ onChange }) => (
    <button
      onClick={() =>
        onChange({
          destination: "dataset",
          dataset: "dataset",
          sampling_rate: 25,
          column_span_mapping: [{ column_id: "column", span_field: "input" }],
        })
      }
    >
      Choose dataset mapping
    </button>
  ),
}));

function show(client = new QueryClient({
  defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
})) {
  render(
    <QueryClientProvider client={client}>
      <ProjectAutomationRules projectId="project" />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Automation rules" }));
}

// The body of a refusal (custom_exception_handler), which the axios layer
// rejects with.
const refusal = (text, statusCode) => ({
  status: false,
  type: statusCode === 403 ? "permission_error" : "validation_error",
  code: statusCode === 403 ? "permission_denied" : "invalid",
  detail: text,
  message: text,
  error: text,
  result: text,
  statusCode,
});

// A rule as ProjectAutomationRuleSerializer answers it
// (futureagi/model_hub/tests/test_project_automation_rules_window.py).
const savedRule = (over) => ({
  id: "rule",
  name: "Route failures",
  queue: null,
  source_type: "observation_span",
  conditions: {
    operator: "and",
    filter: [],
    scope: { project_id: "project" },
  },
  enabled: true,
  trigger_frequency: "hourly",
  organization: "organization",
  created_by: "user",
  created_by_name: "Maya Chen",
  last_triggered_at: null,
  trigger_count: 0,
  routed_count: 0,
  destination: "queue",
  dataset: null,
  project: "project",
  sampling_rate: 100,
  column_span_mapping: [],
  webhook_url: "",
  has_webhook_secret: false,
  action_config: {},
  created_at: "2026-12-24T18:27:22.436942Z",
  ...over,
});
const listed = (...results) =>
  get.mockResolvedValue({
    data: {
      count: results.length,
      next: null,
      previous: null,
      results,
      total_pages: 1,
      current_page: 1,
    },
  });
const choose = async (action) => {
  fireEvent.click(
    await screen.findByRole("button", { name: "Actions for Route failures" }),
  );
  fireEvent.click(await screen.findByRole("menuitem", { name: action }));
};

beforeEach(() => {
  vi.clearAllMocks();
  remove.mockResolvedValue({ status: 204, data: "" });
  get.mockResolvedValue({ data: { results: [], next: null } });
  post.mockResolvedValue({ data: {} });
  patch.mockResolvedValue({ data: {} });
});

const datasetCaches = [
  ["dataset-detail", "dataset", 0, [], [], ""],
  ["dataset-detail", "dataset", 1, [{ filter: "active" }], [], "search"],
  ["dataset-detail-average", "dataset"],
  ["get-dataset-detail", "dataset", {}],
  ["evals-summary", "dataset", [], [], null],
  ["annotation-summary", "dataset", [], null],
  ["prompt-summary", "dataset", []],
  ["datasets", "list", 1, 25, "", "name", "asc"],
  ["datasets", "query", { folder: "all" }],
  ["datasets", "details", "organization", "workspace", "dataset"],
  ["develop", "dataset-list"],
  ["develop", "dataset-name-list"],
];
const queueCaches = [
  ["annotation-queues", "list", {}],
  ["annotation-queues", "detail", "queue"],
  ["annotation-queues", "progress", "queue"],
  ["annotation-queues", "analytics", "queue"],
  ["queue-items", "queue", "list", { status: "pending" }],
  ["automation-rules", "queue", "list"],
  ["annotate-next-item", "queue", { status: "pending" }],
];

async function prepareRun(destination) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity }, mutations: { retry: false } },
  });
  [...datasetCaches, ...queueCaches, ["dataset-detail", "other-dataset", 0], ["queue-items", "other-queue"]].forEach((key) =>
    client.setQueryData(key, { cached: true }),
  );
  get.mockResolvedValue({ data: { results: [{
    id: "rule", name: "Route failures", enabled: true, destination,
    dataset: "dataset", queue: "queue", sampling_rate: 100,
  }] } });
  show(client);
  await screen.findByText("Route failures");
  return client;
}

async function runNow() {
  fireEvent.click(screen.getByRole("button", { name: "Actions for Route failures" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Run now" }));
}

describe("run destination cache refresh", () => {
  it.each([
    ["dataset", datasetCaches],
    ["queue", queueCaches],
  ])("invalidates inactive %s rows, summary, and list caches after a successful Run", async (destination, keys) => {
    const client = await prepareRun(destination);
    post.mockResolvedValue({ data: { added: 1 } });
    await runNow();
    await waitFor(() => {
      for (const key of keys) {
        expect(client.getQueryState(key)?.isInvalidated, JSON.stringify(key)).toBe(true);
      }
    });
    expect(post).toHaveBeenCalledWith("/model-hub/projects/project/automation-rules/rule/evaluate/", {});
    expect(client.getQueryState(["dataset-detail", "other-dataset", 0]).isInvalidated).toBe(false);
    expect(client.getQueryState(["queue-items", "other-queue"]).isInvalidated).toBe(false);
    // The non-destination table is unaffected, even if the rule retains both IDs.
    const untouched = destination === "dataset" ? queueCaches[4] : datasetCaches[0];
    expect(client.getQueryState(untouched).isInvalidated).toBe(false);
    client.clear();
  });

  it("does not invalidate destination data after a failed Run", async () => {
    const client = await prepareRun("dataset");
    // ProjectAutomationRuleViewSet.evaluate answers its own 400.
    const error = "Rule is disabled. Enable it before running.";
    const counts = { matched: 0, added: 0, duplicates: 0 };
    post.mockRejectedValue({ ...counts, error, statusCode: 400 });
    await runNow();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(error, { variant: "error" }),
    );
    for (const key of [...datasetCaches, ...queueCaches]) {
      expect(client.getQueryState(key).isInvalidated).toBe(false);
    }
    client.clear();
  });

  it("does not invalidate destination data when only toggling a rule", async () => {
    const client = await prepareRun("dataset");
    fireEvent.click(screen.getByRole("checkbox", { name: "Enable Route failures" }));
    await waitFor(() => expect(patch).toHaveBeenCalled());
    for (const key of [...datasetCaches, ...queueCaches]) {
      expect(client.getQueryState(key).isInvalidated).toBe(false);
    }
    client.clear();
  });
});

describe("project automation entry", () => {
  it("creates a queue-independent scheduled dataset rule using the project scope", async () => {
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Create rule" }));
    fireEvent.change(screen.getByLabelText(/Rule name/), {
      target: { value: "Training sample" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Choose dataset mapping" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        "/model-hub/projects/project/automation-rules/",
        expect.objectContaining({
          name: "Training sample",
          queue: null,
          destination: "dataset",
          dataset: "dataset",
          sampling_rate: 25,
          trigger_frequency: "hourly",
          conditions: expect.objectContaining({
            scope: { project_id: "project" },
          }),
          column_span_mapping: [{ column_id: "column", span_field: "input" }],
        }),
      ),
    );
  });

  it("shows routed items and disables a rule through its project endpoint", async () => {
    get.mockResolvedValue({
      data: {
        results: [
          {
            id: "rule",
            name: "Route failures",
            destination: "dataset",
            enabled: true,
            routed_count: 42,
            trigger_count: 9,
            sampling_rate: 25,
          },
        ],
      },
    });
    show();
    expect(await screen.findByText("42")).toBeInTheDocument();
    expect(screen.queryByText("9")).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Enable Route failures" }),
    );
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(
        "/model-hub/projects/project/automation-rules/rule/",
        { enabled: false },
      ),
    );
  });

  it("keeps server errors visible without claiming a successful save", async () => {
    const limit = "You've reached the 5 automation rules limit";
    post.mockRejectedValue(refusal(limit, 403));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Create rule" }));
    fireEvent.change(screen.getByLabelText(/Rule name/), {
      target: { value: "Invalid destination" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Choose dataset mapping" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(limit);
    expect(
      screen.getByRole("button", { name: "Save rule" }),
    ).toBeInTheDocument();
  });

  it("starts nothing by itself and says when a rule runs", async () => {
    listed();
    show();
    expect(
      await screen.findByText(/Nothing runs until you save a rule/),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Create rule" }));
    expect(
      screen.getByText(
        "Runs hourly by itself while the rule is on, the first time within an hour of saving.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Without a condition, every span of this project matches/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await screen.findByText(/Nothing runs until you save a rule/);
    expect(get).toHaveBeenCalledWith(
      "/model-hub/projects/project/automation-rules/",
      { params: { page: 1, limit: 25 } },
    );
    [post, patch, remove].forEach((write) =>
      expect(write).not.toHaveBeenCalled(),
    );
  });

  it("names every destination and how often each rule runs", async () => {
    listed(
      savedRule({ id: "1", name: "one", trigger_frequency: "manual" }),
      savedRule({ id: "2", name: "two", destination: "dataset" }),
      savedRule({
        id: "3",
        name: "three",
        destination: "webhook",
        trigger_frequency: "daily",
        last_triggered_at: "2026-12-24T18:27:24.104374Z",
      }),
      savedRule({ id: "4", name: "four", destination: "add_tags" }),
    );
    show();
    const row = async (name) =>
      (await screen.findByText(name)).closest("tr").textContent;
    expect(await row("one")).toMatch(
      /Annotation queue.*Manually.*No completed run yet/,
    );
    expect(await row("two")).toMatch(/Dataset.*Every hour/);
    expect(await row("three")).toMatch(/Webhook.*Daily.*Last run .*2026/);
    expect(await row("four")).toMatch(/Tags on traces/);
  });

  // The answers of evaluate_action_rule and evaluate_dataset_rule
  // (test_a_webhook_run_answers_how_many_failed_and_how_many_wait in
  // futureagi/model_hub/tests/test_annotation_automation_and_pairwise_queues.py).
  const webhookRule = {
    destination: "webhook",
    webhook_url: "https://hooks.example.com/events",
    has_webhook_secret: true,
    action_config: { include_io: false, rate_limit_per_hour: 2 },
  };
  it.each([
    [
      "a webhook that does not answer",
      webhookRule,
      { matched: 60, sampled: 60, added: 0, failed: 2, deferred: 58 },
      "0 items routed. 2 deliveries failed. Check that the webhook address answers; the next run tries again. 58 items wait for a later run: the limit of 2 deliveries an hour is reached.",
      "warning",
      "Run now: 2 deliveries failed, 58 waiting",
    ],
    [
      "a webhook at its hourly limit",
      webhookRule,
      { matched: 60, sampled: 60, added: 0, failed: 0, deferred: 60 },
      "0 items routed. 60 items wait for a later run: the limit of 2 deliveries an hour is reached.",
      "info",
      "Run now: 60 waiting",
    ],
    [
      "a webhook run that ended for its time",
      { ...webhookRule, action_config: { rate_limit_per_hour: 1000 } },
      { matched: 60, sampled: 60, added: 1, failed: 0, deferred: 59 },
      "1 item routed. 59 items wait for a later run.",
      "info",
      "Run now: 59 waiting",
    ],
    [
      "tags that were not saved",
      { destination: "add_tags", action_config: { tags: ["review"] } },
      { matched: 3, sampled: 3, added: 2, failed: 1 },
      "2 items routed. 1 item failed; the next run tries again.",
      "warning",
      "Run now: 1 item failed",
    ],
    [
      "rows the dataset refuses",
      { destination: "dataset", dataset: "dataset" },
      { matched: 5, sampled: 5, added: 2 },
      "2 items routed. 3 rows left out: the values do not fit the dataset.",
      "warning",
      "Run now: 3 rows left out",
    ],
  ])(
    "says what a run did not deliver: %s",
    async (_case, rule, counts, message, variant, line) => {
      listed(
        savedRule({
          source_type: "trace",
          last_triggered_at: "2026-12-24T18:27:24.104374Z",
          ...rule,
        }),
      );
      post.mockResolvedValue({ data: { ...counts, duplicates: 0 } });
      show();
      await choose("Run now");
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(message, {
          variant,
          autoHideDuration: 8000,
        }),
      );
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(await screen.findByText(line)).toBeInTheDocument();

      // A clean run takes the line away again.
      post.mockResolvedValue({
        data: { matched: 1, sampled: 1, added: 1, duplicates: 0 },
      });
      await choose("Run now");
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenLastCalledWith("1 item routed", {
          variant: "success",
        }),
      );
      expect(screen.queryByText(line)).toBeNull();
    },
  );

  it("edits a webhook rule of a queue without its queue or its secret", async () => {
    listed(
      savedRule({
        destination: "webhook",
        queue: "queue",
        webhook_url: "https://hooks.example.com/events",
        has_webhook_secret: true,
        action_config: { include_io: false, rate_limit_per_hour: 50 },
      }),
    );
    show();
    await choose("Edit");
    fireEvent.change(await screen.findByLabelText(/Rule name/), {
      target: { value: "Renamed" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch).toHaveBeenCalledWith(
      "/model-hub/projects/project/automation-rules/rule/",
      {
        name: "Renamed",
        destination: "webhook",
        sampling_rate: 100,
        webhook_url: "https://hooks.example.com/events",
        action_config: { include_io: false, rate_limit_per_hour: 50 },
        source_type: "observation_span",
        trigger_frequency: "hourly",
        conditions: {
          operator: "and",
          filter: [],
          scope: { project_id: "project" },
        },
      },
    );
  });

  it("keeps a queue rule on its queue when it is edited", async () => {
    listed(savedRule({ queue: "queue" }));
    show();
    await choose("Edit");
    fireEvent.click(await screen.findByRole("button", { name: "Save rule" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1]).toMatchObject({
      destination: "queue",
      queue: "queue",
    });
  });

  it("deletes a rule only after the person confirms", async () => {
    listed(savedRule());
    show();
    await choose("Delete");
    expect(remove).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(remove).toHaveBeenCalledWith(
        "/model-hub/projects/project/automation-rules/rule/",
      ),
    );
  });
});
