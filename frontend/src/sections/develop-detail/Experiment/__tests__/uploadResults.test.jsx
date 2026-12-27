// Upload results: a file names its rows by number, row id or example id, and the
// run it creates is planned by the example ids of a dataset version. Answers
// have the server's shape (views/develop_dataset.py, views/dataset_versions.py,
// views/experiment_run_api.py).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { exampleIdOfRow } from "src/api/develop/upload-rows";
import { ExperimentFormContext } from "../ExperimentFormContext";
import { newRunCard } from "../experimentFormValues";
import { experimentBodyOfValues } from "../experimentBody";
import { wireExperimentBody } from "../serverBody";
import { PROMPT_CONFIG_TYPE } from "../constants";
import ExternalRunCard from "../ExternalRunCard";
import { parseUploadedResults } from "../uploadResultsModel";

const runs = vi.hoisted(() => ({ create: vi.fn(), results: vi.fn() }));
vi.mock("src/generated/api-contracts/api", async (importOriginal) => ({
  ...(await importOriginal()),
  externalExperimentRunsCreate: runs.create,
  externalExperimentRunResultsIngest: runs.results,
}));

const DATASET = "d0000000-0000-4000-8000-000000000001";
const VERSION = "e0000000-0000-4000-8000-000000000001";
const CAPTURE = "e0000000-0000-4000-8000-000000000002";
const PARTIAL = "e0000000-0000-4000-8000-000000000003";
const COLUMN = "c0000000-0000-4000-8000-000000000001";
const id = (prefix, n) =>
  `${prefix}0000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
// 600 rows: the table is read in pages of 500, and the wizard holds only 50.
const ROWS = Array.from({ length: 600 }, (_, i) => ({
  row_id: id("a", i + 1),
  // A deleted row leaves a gap in `order`; a number counts the rows shown.
  order: i < 2 ? i : i + 5,
  [COLUMN]: { cell_value: `question ${i + 1}` },
}));
const exampleOf = (rowId) => rowId.replace(/^a/, "b");

const tableAnswer = ({ params }) => ({
  data: {
    status: true,
    result: {
      column_config: [{ id: COLUMN, name: "question", data_type: "text" }],
      table: ROWS.slice(
        params.current_page_index * params.page_size,
        (params.current_page_index + 1) * params.page_size,
      ),
      metadata: { total_rows: ROWS.length },
    },
  },
});
const itemsAnswer = (rowIds, { params }) => ({
  data: {
    status: true,
    result: {
      // Not in table order: only `legacy_row` says which row an item is.
      items: [...rowIds]
        .reverse()
        .slice(params.offset, params.offset + params.limit)
        .map((rowId) => ({ legacy_row: rowId, example_id: exampleOf(rowId) })),
      has_more: params.offset + params.limit < rowIds.length,
    },
  },
});

const state = { form: null, captured: null };
function Harness({ values }) {
  const form = useForm({
    defaultValues: {
      datasetVersionId: null,
      userEvalMetrics: [],
      promptConfig: [
        { ...newRunCard(PROMPT_CONFIG_TYPE.EXTERNAL), runName: "agent@main" },
      ],
      ...values,
    },
  });
  state.form = form;
  return (
    <ExperimentFormContext.Provider
      value={{ datasetId: DATASET, savedVersions: state.versions }}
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
// eslint-disable-next-line react/prop-types
Harness.propTypes = { values: () => null };

const open = (values) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Harness values={values} />
    </QueryClientProvider>,
  );
const upload = (text) => {
  fireEvent.change(screen.getByTestId("upload-results-text"), {
    target: { value: text },
  });
  fireEvent.click(screen.getByTestId("upload-results-submit"));
};
const lines = (...records) => records.map((r) => JSON.stringify(r)).join("\n");

beforeEach(() => {
  state.versions = [];
  state.captured = null;
  vi.spyOn(axios, "get").mockImplementation(async (url, config) => {
    if (url === endpoints.develop.getDatasetDetail(DATASET))
      return tableAnswer(config);
    if (url === endpoints.develop.versions.table(DATASET, VERSION))
      return tableAnswer(config);
    if (url === endpoints.develop.versions.detail(DATASET, VERSION))
      return itemsAnswer(
        ROWS.map((r) => r.row_id),
        config,
      );
    if (url === endpoints.develop.versions.detail(DATASET, CAPTURE))
      return itemsAnswer(
        state.captured.items.map((i) => i.legacy_row_id),
        config,
      );
    throw new Error(`unexpected read ${url}`);
  });
  vi.spyOn(axios, "post").mockImplementation(async (url, body) => {
    expect(url).toBe(endpoints.develop.versions.list(DATASET));
    state.captured = body;
    return { data: { status: true, result: { id: CAPTURE } } };
  });
  runs.create.mockImplementation(async (body) => ({
    data: { status: true, result: { id: body.run_id, label: "#7" } },
  }));
  runs.results.mockImplementation(async (runId) => ({
    data: { status: true, result: { run: { id: runId, label: "#7" } } },
  }));
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  runs.create.mockReset();
  runs.results.mockReset();
});

const planned = () => runs.create.mock.calls.at(-1)[0];

describe("a file that names rows by number", () => {
  it("uploads on a dataset with no saved version, against a snapshot of the named rows", async () => {
    open();
    upload(
      lines(
        { number: 1, output: "one" },
        { number: 3, output: "three" },
        { number: 600, output: "last" },
      ),
    );

    await screen.findByTestId("upload-results-created");
    // Row 3 is the third row shown, whatever its stored order.
    const wanted = [ROWS[0], ROWS[2], ROWS[599]];
    expect(state.captured).toEqual({
      items: wanted.map((row, i) => ({
        input: { question: ["question 1", "question 3", "question 600"][i] },
        legacy_row_id: row.row_id,
      })),
      description: "Uploaded results snapshot",
      metadata: { capture: "external-runner-v1", column_order: ["question"] },
    });
    expect(planned()).toMatchObject({
      dataset_version_id: CAPTURE,
      expected_items: wanted.map((row) => ({
        example_id: exampleOf(row.row_id),
        trial_number: 1,
      })),
    });
    const sent = runs.results.mock.calls[0][1].items;
    expect(sent.map((i) => [i.example_id, i.output])).toEqual([
      [exampleOf(ROWS[0].row_id), "one"],
      [exampleOf(ROWS[2].row_id), "three"],
      [exampleOf(ROWS[599].row_id), "last"],
    ]);
    expect(Object.keys(sent[0])).not.toContain("line");
  });

  it("uses the picked version as it is", async () => {
    open({ datasetVersionId: VERSION });
    upload(lines({ number: 2, output: "two" }));
    await screen.findByTestId("upload-results-created");
    expect(axios.post).not.toHaveBeenCalled();
    expect(planned()).toMatchObject({
      dataset_version_id: VERSION,
      expected_items: [
        { example_id: exampleOf(ROWS[1].row_id), trial_number: 1 },
      ],
    });
  });

  it("creates nothing for a row the dataset does not have", async () => {
    open();
    upload(lines({ number: 1, output: "a" }, { number: 601, output: "b" }));
    expect(
      await screen.findByText(
        "Line 2: there is no row 601. The dataset has 600 rows.",
      ),
    ).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();
    expect(runs.create).not.toHaveBeenCalled();
  });
});

describe("a file that names rows by id", () => {
  it("takes the grid's row id and a saved version's example id", async () => {
    // The newest version is an earlier upload's copy of a few rows: it says
    // nothing about the others.
    state.versions = [
      { id: PARTIAL, item_count: 3 },
      { id: VERSION, item_count: 600 },
    ];
    open();
    upload(
      lines(
        { id: ROWS[4].row_id, output: "by row" },
        { example_id: exampleOf(ROWS[5].row_id), output: "by example" },
      ),
    );
    await screen.findByTestId("upload-results-created");
    expect(planned().expected_items.map((i) => i.example_id)).toEqual([
      exampleOf(ROWS[4].row_id),
      exampleOf(ROWS[5].row_id),
    ]);
  });

  it("knows a row's own example id without any version", async () => {
    // The same pair is checked against the server's rule in
    // futureagi/model_hub/tests/test_trace_run_scoring.py.
    expect(exampleIdOfRow(ROWS[0].row_id)).toBe(
      "edf4010e-27b2-5407-9553-ac5324a71461",
    );
    open();
    upload(
      lines({ example_id: exampleIdOfRow(ROWS[599].row_id), output: "last" }),
    );
    await screen.findByTestId("upload-results-created");
    expect(state.captured.items.map((i) => i.legacy_row_id)).toEqual([
      ROWS[599].row_id,
    ]);
  });

  it("refuses the same row named twice in two ways", async () => {
    open();
    upload(
      lines({ number: 5, output: "a" }, { id: ROWS[4].row_id, output: "b" }),
    );
    expect(
      await screen.findByText(/Line 2: the same row and trial as line 1/),
    ).toBeInTheDocument();
    expect(runs.create).not.toHaveBeenCalled();
  });

  it("names an id that is no row", async () => {
    open();
    upload(lines({ id: id("f", 1), output: "a" }));
    expect(
      await screen.findByText(/Line 1: no row of this dataset has the id/),
    ).toBeInTheDocument();
  });
});

describe("after the upload", () => {
  it("goes on with the same run after a lost connection", async () => {
    runs.results.mockRejectedValueOnce(new Error("Network Error"));
    open();
    upload(lines({ number: 1, output: "one" }));
    await screen.findByTestId("upload-results-api-error");
    fireEvent.click(screen.getByTestId("upload-results-submit"));
    await screen.findByTestId("upload-results-created");
    const [first, second] = runs.create.mock.calls.map(([body]) => body);
    expect(second).toEqual(first);
    expect(axios.post).toHaveBeenCalledTimes(1);
  });

  it("links the run, and no longer blocks the runs beside it", async () => {
    open();
    upload(lines({ number: 1, output: "one" }));
    expect(
      await screen.findByRole("link", { name: "Open run" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET}?tab=experiments&run=${planned().run_id}`,
    );
    const values = state.form.getValues();
    const wire = (promptConfig) =>
      wireExperimentBody(
        experimentBodyOfValues(
          { ...values, experimentType: "llm", promptConfig },
          { datasetId: DATASET },
        ),
      );
    const prompt = {
      targetType: "prompt",
      promptId: id("9", 1),
      promptVersion: id("9", 2),
      model: [{ value: "gpt-4o-mini" }],
    };
    const beside = wire([...values.promptConfig, prompt]);
    expect(beside.blocks).toEqual([]);
    expect(beside.body.prompt_config).toHaveLength(1);
    expect(wire(values.promptConfig).blocks[0].text).toMatch(
      /already saved as a run of their own/,
    );
    // Not uploaded yet: Run says what to do.
    const waiting = { ...values.promptConfig[0], uploadedRun: undefined };
    expect(wire([waiting, prompt]).blocks[0].text).toMatch(
      /Upload these results from their card first/,
    );
  });
});

it("reads a number, an id or an example id, and refuses anything else", () => {
  const row = (record) => parseUploadedResults(JSON.stringify(record));
  expect(row({ number: 2, output: "x" }).items[0].row).toEqual({ number: 2 });
  expect(row({ id: id("A", 1), output: "x" }).items[0].row).toEqual({
    id: id("a", 1),
  });
  expect(row({ number: 0, output: "x" }).error).toMatch(/row number from 1/);
  expect(row({ output: "x" }).error).toMatch(/row number from 1/);
});
