// Upload results as an experiment source: parses JSONL/JSON results, validates
// them against the external-run API contract, creates an external run and
// ingests result batches through /model-hub/experiment-runs/.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import {
  ExternalExperimentRunResultsIngestBody,
  ExternalExperimentRunsCreateBody,
} from "src/generated/api-contracts/api.zod";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { newRunCard } from "../experimentFormValues";
import { PROMPT_CONFIG_TYPE } from "../constants";
import ExternalRunCard from "../ExternalRunCard";

const api = vi.hoisted(() => ({
  createRun: vi.fn(),
  ingestResults: vi.fn(),
}));

vi.mock("src/generated/api-contracts/api", async (importOriginal) => ({
  ...(await importOriginal()),
  externalExperimentRunsCreate: (...args) => api.createRun(...args),
  externalExperimentRunResultsIngest: (...args) => api.ingestResults(...args),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET_ID = "11111111-1111-4111-8111-111111111111";
const VERSION_ID = "22222222-2222-4222-8222-222222222222";
const METRIC_A = "33333333-3333-4333-8333-333333333333";
const METRIC_B = "44444444-4444-4444-8444-444444444444";
const ROW_1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ROW_2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

const ROWS = [
  { row_id: ROW_1, order: 0 },
  { row_id: ROW_2, order: 1 },
];

function Harness({ cardOverrides = {}, versionId = VERSION_ID, context = {} }) {
  const form = useForm({
    defaultValues: {
      datasetVersionId: versionId,
      userEvalMetrics: [{ id: METRIC_A }, { id: METRIC_B }],
      promptConfig: [
        {
          ...newRunCard(PROMPT_CONFIG_TYPE.EXTERNAL),
          runName: "offline-eval-v1",
          ...cardOverrides,
        },
      ],
    },
  });
  return (
    <ExperimentFormContext.Provider
      value={{
        datasetId: DATASET_ID,
        rows: ROWS,
        savedVersions: [{ id: VERSION_ID, name: "v1" }],
        runsById: {},
        ...context,
      }}
    >
      <ExternalRunCard
        control={form.control}
        setValue={form.setValue}
        fieldPrefix="promptConfig.0"
        letters={["A"]}
      />
    </ExperimentFormContext.Provider>
  );
}
Harness.propTypes = {
  cardOverrides: PropTypes.object,
  versionId: PropTypes.string,
  context: PropTypes.object,
};

const open = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <Harness {...props} />
    </QueryClientProvider>,
  );

beforeEach(() => {
  api.createRun.mockImplementation((body) =>
    Promise.resolve({
      status: 200,
      data: {
        status: true,
        result: {
          id: body.run_id,
          ordinal: 4,
          label: "#4",
          app_url: null,
          dataset_id: DATASET_ID,
          dataset_version_id: body.dataset_version_id,
          experiment_id: body.experiment_id ?? null,
          task_kind: "external",
          status: "queued",
          expected_items: body.expected_items,
          evaluator_bindings: [],
          model_config: body.model_config ?? {},
          metadata: body.metadata ?? {},
          started_at: null,
          completed_at: null,
          created_at: "2026-12-01T00:00:00Z",
          updated_at: "2026-12-01T00:00:00Z",
        },
      },
    }),
  );
  api.ingestResults.mockImplementation((runId, body) =>
    Promise.resolve({
      status: 200,
      data: {
        status: true,
        result: {
          run: {
            id: runId,
            ordinal: 4,
            label: "#4",
            status: "completed",
          },
          items: body.items.map((item, idx) => ({
            id: `00000000-0000-4000-8000-${String(idx + 1).padStart(12, "0")}`,
            example_id: item.example_id,
            trial_number: item.trial_number,
            receipt_key: item.receipt_key,
            status: item.status,
            trace_id: item.trace_id ?? null,
            root_span_id: item.root_span_id ?? null,
            score_refs: [],
          })),
        },
      },
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Upload results card creates a run and ingests results", () => {
  it("parses JSONL results, creates an external run, and ingests contracted items", async () => {
    open();
    const input = screen.getByTestId("upload-results-text");
    const jsonl = [
      JSON.stringify({
        example_id: ROW_1,
        output: "Refund processed.",
        latency_ms: 420,
        cost_usd: 0.002,
        trace_id: "trace-1",
      }),
      JSON.stringify({
        number: 2,
        trial: 2,
        error: "upstream timeout",
      }),
    ].join("\n");

    fireEvent.change(input, { target: { value: jsonl } });
    expect(screen.getByTestId("upload-results-summary")).toHaveTextContent(
      /2 results ready/i,
    );

    const submit = screen.getByTestId("upload-results-submit");
    expect(submit).not.toBeDisabled();
    fireEvent.click(submit);

    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(api.ingestResults).toHaveBeenCalledTimes(1));

    const [createBody] = api.createRun.mock.calls[0];
    expect(
      ExternalExperimentRunsCreateBody.safeParse(createBody).success,
    ).toBe(true);
    expect(createBody).toMatchObject({
      dataset_version_id: VERSION_ID,
      expected_items: [
        { example_id: ROW_1, trial_number: 1 },
        { example_id: ROW_2, trial_number: 2 },
      ],
      evaluator_metric_ids: [METRIC_A, METRIC_B],
      model_config: { source: "upload", name: "offline-eval-v1" },
      metadata: { run_name: "offline-eval-v1" },
    });

    const [ingestRunId, ingestBody] = api.ingestResults.mock.calls[0];
    expect(ingestRunId).toBe(createBody.run_id);
    expect(
      ExternalExperimentRunResultsIngestBody.safeParse(ingestBody).success,
    ).toBe(true);
    expect(ingestBody.items).toEqual([
      {
        example_id: ROW_1,
        trial_number: 1,
        receipt_key: `${createBody.run_id}:${ROW_1}:1`,
        status: "completed",
        output: "Refund processed.",
        error: null,
        trace_id: "trace-1",
        root_span_id: null,
        latency_ms: 420,
        token_usage: null,
        cost: 0.002,
        score_refs: [],
      },
      {
        example_id: ROW_2,
        trial_number: 2,
        receipt_key: `${createBody.run_id}:${ROW_2}:2`,
        status: "failed",
        output: null,
        error: "upstream timeout",
        trace_id: null,
        root_span_id: null,
        latency_ms: null,
        token_usage: null,
        cost: null,
        score_refs: [],
      },
    ]);

    expect(await screen.findByTestId("upload-results-created")).toHaveTextContent(
      /#4.*2 results uploaded/i,
    );
  });

  it("uploads results from a JSON file in batches of at most 100 items", async () => {
    open();
    const results = Array.from({ length: 105 }, (_, i) => ({
      example_id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      trial: 1,
      output: `answer-${i + 1}`,
    }));
    const payload = JSON.stringify({ results });
    const file = {
      name: "results.json",
      text: () => Promise.resolve(payload),
    };
    const fileInput = screen.getByTestId("upload-results-file");
    fireEvent.change(fileInput, { target: { files: [file] } });

    await waitFor(() =>
      expect(screen.getByTestId("upload-results-summary")).toHaveTextContent(
        /105 results ready/i,
      ),
    );

    fireEvent.click(screen.getByTestId("upload-results-submit"));

    await waitFor(() => expect(api.createRun).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(api.ingestResults).toHaveBeenCalledTimes(2));

    expect(api.ingestResults.mock.calls[0][1].items).toHaveLength(100);
    expect(api.ingestResults.mock.calls[1][1].items).toHaveLength(5);
    for (const [, batch] of api.ingestResults.mock.calls) {
      expect(
        ExternalExperimentRunResultsIngestBody.safeParse(batch).success,
      ).toBe(true);
    }
  });

  it("rejects duplicate (example_id, trial) rows and malformed JSON before calling the API", () => {
    open();
    const input = screen.getByTestId("upload-results-text");

    fireEvent.change(input, { target: { value: "{not valid json" } });
    expect(screen.getByTestId("upload-results-error")).toBeVisible();
    expect(screen.getByTestId("upload-results-submit")).toBeDisabled();

    const dup = [
      JSON.stringify({ example_id: ROW_1, trial: 1, output: "a" }),
      JSON.stringify({ example_id: ROW_1, trial: 1, output: "b" }),
    ].join("\n");
    fireEvent.change(input, { target: { value: dup } });
    expect(screen.getByTestId("upload-results-error")).toHaveTextContent(
      /duplicate/i,
    );
    expect(screen.getByTestId("upload-results-submit")).toBeDisabled();
    expect(api.createRun).not.toHaveBeenCalled();
  });

  it("keeps read-only kept external runs unchanged when editing an experiment", () => {
    const runId = "99999999-9999-4999-8999-999999999999";
    open({
      cardOverrides: { runId, readOnly: true, runName: "kept-run" },
      context: {
        runsById: {
          [runId]: {
            id: runId,
            name: "kept-run",
            label: "#1A",
            status: "COMPLETED",
            progress: { done: 2, total: 2 },
          },
        },
      },
    });
    expect(screen.getByTestId("kept-run-name")).toHaveTextContent("kept-run");
    expect(screen.queryByTestId("upload-results-text")).toBeNull();
  });
});
