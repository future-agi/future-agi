import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ProjectAutomationRules from "../project-automation-rules";

const { get, post, patch } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get, post, patch },
  endpoints: {
    project: {
      automationRules: (projectId) => `/model-hub/projects/${projectId}/automation-rules/`,
      automationRule: (projectId, id) =>
        `/model-hub/projects/${projectId}/automation-rules/${id}/`,
      automationRuleRun: (projectId, id) =>
        `/model-hub/projects/${projectId}/automation-rules/${id}/evaluate/`,
    },
  },
}));
vi.mock(
  "src/api/annotation-queues/annotation-queues",
  async (importOriginal) => {
    const actual = await importOriginal();
    return {
      invalidateAutomationRuleDestination:
        actual.invalidateAutomationRuleDestination,
      useAnnotationQueuesList: () => ({ data: { results: [] } }),
      extractErrorMessage: (_error, fallback) => fallback,
    };
  },
);
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/annotations/queues/view/create-rule-dialog", () => ({
  // eslint-disable-next-line react/prop-types -- test-only scope renderer
  RuleScopePicker: ({ scope }) => <div>Project {scope.project_id}</div>,
  RuleFilterSection: () => <div>Canonical Observe filters</div>,
}));
vi.mock("src/sections/annotations/queues/view/rule-destination-fields", () => ({
  defaultDestination: {
    destination: "queue",
    sampling_rate: 100,
    column_span_mapping: [],
  },
  destinationReady: (value) => Boolean(value.dataset),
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

beforeEach(() => {
  vi.clearAllMocks();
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
    post.mockRejectedValue(new Error("forbidden"));
    await runNow();
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledWith("Could not update rule", { variant: "error" }));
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
    post.mockRejectedValue(new Error("forbidden"));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Create rule" }));
    fireEvent.change(screen.getByLabelText(/Rule name/), {
      target: { value: "Invalid destination" },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Choose dataset mapping" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not save rule",
    );
    expect(
      screen.getByRole("button", { name: "Save rule" }),
    ).toBeInTheDocument();
  });
});
