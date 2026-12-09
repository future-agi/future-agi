// Traces I already have as a run source: the card previews the match on the
// server, then sends the create body. Nothing is created by the preview.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { DEFAULT_TRACES, newRunCard } from "../experimentFormValues";
import { PROMPT_CONFIG_TYPE } from "../constants";
import LinkedTracesCard from "../LinkedTracesCard";
import { traceRunBody } from "../linkedTracesModel";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: api,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetDatasetColumns: () => ({ data: [] }),
}));

const URL = "/model-hub/datasets/ds-1/trace-runs/";
const PROJECTS = [{ id: "p1", name: "Support bot" }];
const RUN = { id: "run-1", task_kind: "external" };
const summary = {
  matched: 12,
  unmatched: 2,
  unmatched_span_ids: ["s1", "s2"],
  spans_read: 14,
  duplicates: 1,
};

const tracesCard = () => ({
  ...newRunCard(PROMPT_CONFIG_TYPE.TRACES),
  traces: { ...DEFAULT_TRACES, project_id: "p1" },
});

function Harness() {
  const form = useForm({
    defaultValues: {
      datasetVersionId: "v1",
      userEvalMetrics: [{ id: "m1" }, { id: "m2" }],
      promptConfig: [tracesCard()],
    },
  });
  return (
    <ExperimentFormContext.Provider value={{ datasetId: "ds-1" }}>
      <LinkedTracesCard
        control={form.control}
        setValue={form.setValue}
        fieldPrefix="promptConfig.0"
        letters={["A"]}
      />
    </ExperimentFormContext.Provider>
  );
}

const open = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Harness />
    </QueryClientProvider>,
  );
const traceRunCalls = () =>
  api.post.mock.calls.filter(([url]) => String(url) === URL);

beforeEach(() => {
  api.get.mockImplementation((url) =>
    Promise.resolve(
      url === endpoints.project.listProjects()
        ? { data: { result: { projects: PROJECTS } } }
        : { data: { result: {} } },
    ),
  );
  api.post.mockImplementation((url, body) =>
    Promise.resolve({
      data: {
        status: true,
        result: body.preview ? summary : { ...summary, run: RUN },
      },
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("trace run create body", () => {
  it("carries the agreed fields and defaults the match key", () => {
    const body = traceRunBody({
      traces: { ...DEFAULT_TRACES, project_id: "p1", window: "24h" },
      datasetVersionId: "v1",
      evaluatorMetricIds: ["m1"],
      preview: false,
      now: new Date("2026-01-02T00:00:00.000Z"),
    });
    expect(body).toEqual({
      dataset_version_id: "v1",
      project_id: "p1",
      match_key: "example_id",
      window: { start: "2026-01-01T00:00:00.000Z", end: null },
      filters: [],
      evaluator_metric_ids: ["m1"],
      experiment_id: null,
      run_id: null,
      preview: false,
    });
  });
});

describe("Traces I already have card", () => {
  it("previews the match before starting and creates nothing", async () => {
    open();
    await waitFor(() => expect(traceRunCalls()).toHaveLength(1));
    const [, body] = traceRunCalls()[0];
    expect(body).toMatchObject({
      preview: true,
      project_id: "p1",
      dataset_version_id: "v1",
      match_key: "example_id",
    });
    expect(
      await screen.findByText(/12 of 14 traces matched/),
    ).toBeInTheDocument();
    expect(screen.getByTestId("linked-match-line")).toHaveTextContent(
      /2 not matched/,
    );
  });

  it("sends the create body when the person starts the run", async () => {
    open();
    const start = await screen.findByTestId("linked-start");
    await waitFor(() => expect(start).not.toBeDisabled());
    fireEvent.click(start);
    await waitFor(() => expect(traceRunCalls()).toHaveLength(2));
    const [, body] = traceRunCalls()[1];
    expect(body).toMatchObject({
      preview: false,
      project_id: "p1",
      dataset_version_id: "v1",
      match_key: "example_id",
      evaluator_metric_ids: ["m1", "m2"],
    });
    expect(await screen.findByTestId("linked-started")).toBeInTheDocument();
  });
});
