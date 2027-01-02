// Carry over unchanged rows in the launch build: the wizard runs the dataset's
// current rows (`versions` stays empty) or a saved version (`savedVersions`),
// and the server counts, for either choice, which rows keep their results. The
// count's request is the create's own body, and its answer has the server's
// shape (experiment_carry_over.CarryPlan.summary).
import React from "react";
import PropTypes from "prop-types";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useForm, useWatch } from "react-hook-form";
import axios from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { wizardVersionsOf } from "src/api/develop/experiment-create";
import { useRunExperimentStore } from "../../states";
import { EXPERIMENT_STEP } from "../constants";
import { CarryOverToggle } from "../StartFromExperiment";
import { allCarriedLine, carryOf, costLine } from "../costEstimateModel";
import { startFromPayload } from "../experimentFormValues";
import { carryOverPreviewBody } from "../serverBody";
import { useCarryPreview } from "../useCarryPreview";

const DATASET = "da7a5e70-0000-4000-8000-000000000001";
const SOURCE = "e0e0e0e0-0000-4000-8000-000000000004";
const V1 = "9a8b7c6d-0000-4000-8000-000000000001";
const V2 = "9a8b7c6d-0000-4000-8000-000000000002";
const INPUT = "c0100000-0000-4000-8000-000000000001";
const EXPECTED = "c0100000-0000-4000-8000-000000000002";
const PROMPT = "90000000-0000-4000-8000-000000000001";
const PROMPT_V = "90000000-0000-4000-8000-000000000002";
const GRAPH = "90000000-0000-4000-8000-000000000003";
const GRAPH_V = "90000000-0000-4000-8000-000000000004";
const EVAL = "e7a10000-0000-4000-8000-000000000001";

const COLUMNS = [
  { id: INPUT, name: "input" },
  { id: EXPECTED, name: "expected" },
];

const h = vi.hoisted(() => ({
  launch: true,
  list: [],
  columns: [],
  context: () => ({}),
}));

vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("../ExperimentFormContext", () => ({
  useExperimentForm: () => h.context(),
}));

const saved = (id, created_at) => ({ id, created_at, item_count: 4 });

const variant = (order, carried, to_run, reason = null) => ({
  variant_id: `7a510000-0000-4000-8000-00000000000${order}`,
  order,
  carried,
  to_run,
  reason,
});
/** The server's answer (experiments/v2/carry-over-preview/). */
const counted = (...variants) => ({
  data: {
    status: true,
    result: {
      carry_over: {
        carried: variants.reduce((s, v) => s + v.carried, 0),
        to_run: variants.reduce((s, v) => s + v.to_run, 0),
        variants,
      },
    },
  },
});

let post;
const asked = () => post.mock.calls.map(([, body]) => body);

// The sent form, so a test reads what the toggle writes into it.
let form;
const Harness = ({ values }) => {
  form = useForm({ defaultValues: values });
  useWatch({ control: form.control });
  return <CarryOverToggle control={form.control} setValue={form.setValue} />;
};
Harness.propTypes = { values: PropTypes.object.isRequired };

const prompt = (over = {}) => ({
  targetType: "prompt",
  experimentType: "llm",
  name: "Prompt A",
  promptId: PROMPT,
  promptVersion: PROMPT_V,
  model: [{ id: "m1", value: "gpt-4o-mini", providers: "openai" }],
  modelParams: { "gpt-4o-mini": { temperature: 0.2 } },
  configuration: { toolChoice: "auto", tools: [] },
  outputFormat: "string",
  variables: ["input"],
  // What the Data step writes for {{input}}.
  variableMapping: { input: INPUT },
  ...over,
});
const agent = {
  targetType: "agent",
  experimentType: "llm",
  name: "Support agent",
  agentId: GRAPH,
  agentVersion: GRAPH_V,
  variables: ["input"],
  variableMapping: { input: INPUT },
};

const values = (over = {}) => ({
  name: "Copy",
  experimentType: "llm",
  outputFormat: "string",
  columnId: EXPECTED,
  datasetVersionId: null,
  trials: 1,
  maxConcurrency: 10,
  promptConfig: [prompt()],
  userEvalMetrics: [
    {
      templateId: EVAL,
      name: "Tone",
      config: { mapping: { text: "output" } },
      errorLocalizer: false,
    },
  ],
  startFrom: {
    experimentId: SOURCE,
    label: "Experiment A",
    versionNumber: null,
    versionId: V1,
    carryOver: true,
    versionMoved: false,
  },
  ...over,
});

const line = () => screen.getByTestId("carry-over").textContent;

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true });
  h.launch = true;
  h.columns = COLUMNS;
  h.context = () => ({
    datasetId: DATASET,
    exampleCount: 4,
    mappingColumns: h.columns,
    ...wizardVersionsOf(h.list, h.launch),
  });
  h.list = [
    saved(V2, "2026-01-02T00:00:00Z"),
    saved(V1, "2026-01-01T00:00:00Z"),
  ];
  useRunExperimentStore.setState({ currentStep: EXPERIMENT_STEP.REVIEW });
  post = vi.spyOn(axios, "post").mockResolvedValue(counted(variant(0, 3, 1)));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  setLaunchOverrideForTest(null);
  useRunExperimentStore.setState({ currentStep: 0 });
});

describe("the count of a Start from", () => {
  it("is asked on the current rows, with the body a create sends", async () => {
    render(<Harness values={values()} />);

    expect(line()).toMatch(/Checking which rows are unchanged/);
    await waitFor(() =>
      expect(line()).toMatch(
        /Carry over 3 unchanged rows from Experiment A .*run 1 new rows/,
      ),
    );
    expect(post.mock.calls[0][0]).toBe(
      "/model-hub/experiments/v2/carry-over-preview/",
    );
    // The server refuses variable_mapping on a prompt, and has no version id
    // for the current rows.
    expect(asked()).toEqual([
      {
        dataset_id: DATASET,
        column_id: EXPECTED,
        experiment_type: "llm",
        carry_over_from_experiment_id: SOURCE,
        prompt_config: [
          {
            output_format: "string",
            prompt_id: PROMPT,
            prompt_version: PROMPT_V,
            agent_id: null,
            agent_version: null,
            model: "gpt-4o-mini",
            model_params: {
              providers: "openai",
              logoUrl: "",
              temperature: 0.2,
            },
            configuration: { toolChoice: "auto", tools: [] },
          },
        ],
        user_eval_metrics: [
          {
            template_id: EVAL,
            name: "Tone",
            config: { mapping: { text: "output" } },
            error_localizer: false,
            kb_id: null,
          },
        ],
      },
    ]);
    // The create asks for it once the count says rows are kept.
    expect(startFromPayload(form.getValues())).toEqual({
      start_from_experiment_id: SOURCE,
      carry_over_from_experiment_id: SOURCE,
    });
    // That choice is part of the form, and asks for no second count.
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(asked()).toHaveLength(1);
    expect(line()).toMatch(/Carry over 3 unchanged rows/);
  });

  it("has one request body, whether or not the form already carries", () => {
    const body = (versionMoved) =>
      JSON.stringify(
        carryOverPreviewBody(
          values({ startFrom: { ...values().startFrom, versionMoved } }),
          { datasetId: DATASET, columns: COLUMNS },
        ),
      );
    expect(body(true)).toBe(body(false));
  });

  it("sends an agent graph without its mapping too", async () => {
    render(<Harness values={values({ promptConfig: [agent] })} />);
    await waitFor(() => expect(line()).toMatch(/Carry over 3 unchanged rows/));
    expect(asked()[0].prompt_config).toEqual([
      {
        name: "Support agent",
        agent_id: GRAPH,
        agent_version: GRAPH_V,
      },
    ]);
  });

  it("is asked for a saved version, and for the picked rows and settings", async () => {
    render(<Harness values={values({ datasetVersionId: V2, trials: 2 })} />);
    await waitFor(() => expect(asked()).toHaveLength(1));
    expect(asked()[0]).toMatchObject({ dataset_version_id: V2, trials: 2 });
    cleanup();

    render(
      <Harness values={values({ rowIds: [V1, V2], errorPolicy: "zero" })} />,
    );
    await waitFor(() => expect(asked()).toHaveLength(2));
    expect(asked()[1]).toMatchObject({
      row_ids: [V1, V2],
      error_policy: "zero",
    });
  });

  it("is not asked for the version the source ran on, and says what to do", () => {
    render(<Harness values={values({ datasetVersionId: V1 })} />);
    expect(line()).toMatch(
      /ran on this same dataset version: every row runs again.*Current rows/,
    );
    expect(startFromPayload(form.getValues())).not.toHaveProperty(
      "carry_over_from_experiment_id",
    );
  });

  it("is asked once for several readers, and not for a changed name", async () => {
    const { rerender } = render(
      <>
        <Harness values={values()} />
        <Harness values={values()} />
      </>,
    );
    await waitFor(() => expect(asked()).toHaveLength(1));
    act(() => form.setValue("name", "Another name"));
    rerender(
      <>
        <Harness values={values()} />
        <Harness values={values()} />
      </>,
    );
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(asked()).toHaveLength(1);
  });

  it("is asked again once the form was closed: the rows can have changed", async () => {
    render(<Harness values={values()} />);
    await waitFor(() => expect(asked()).toHaveLength(1));
    cleanup();
    render(<Harness values={values()} />);
    await waitFor(() => expect(asked()).toHaveLength(2));
  });

  it("waits for the count that is running, then asks for the newest form", async () => {
    let answer;
    post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    render(<Harness values={values()} />);
    await waitFor(() => expect(asked()).toHaveLength(1));
    for (const trials of [2, 3]) {
      act(() => form.setValue("trials", trials));
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    expect(asked()).toHaveLength(1);
    expect(line()).toMatch(/Checking which rows are unchanged/);

    await act(async () => answer(counted(variant(0, 1, 3))));
    // The first answer is for a form that is gone.
    await waitFor(() => expect(line()).toMatch(/Carry over 3 unchanged rows/));
    expect(asked().map((body) => body.trials ?? 1)).toEqual([1, 3]);
  });

  it("is not asked before Review", async () => {
    useRunExperimentStore.setState({ currentStep: EXPERIMENT_STEP.DATA });
    render(<Harness values={values()} />);
    await new Promise((resolve) => setTimeout(resolve, 500));
    expect(asked()).toHaveLength(0);
  });

  it("is not asked while the form cannot run", () => {
    const body = (over) =>
      carryOverPreviewBody(values(over), {
        datasetId: DATASET,
        columns: COLUMNS,
      });
    expect(body()).not.toBeNull();
    expect(body({ userEvalMetrics: [] })).toBeNull();
    expect(body({ promptConfig: [] })).toBeNull();
    // A variable that reads another column blocks Run.
    expect(
      body({
        promptConfig: [prompt({ variableMapping: { input: EXPECTED } })],
      }),
    ).toBeNull();
    expect(body({ startFrom: null })).toBeNull();
  });
});

describe("what the carry line says", () => {
  it("gives the server's reason when no row is kept", async () => {
    post.mockResolvedValue(
      counted(variant(0, 0, 4, "the prompt or model settings changed")),
    );
    render(<Harness values={values()} />);
    await waitFor(() =>
      expect(line()).toMatch(
        /No rows can be carried over .*the prompt or model settings changed.*every row runs/,
      ),
    );
    expect(startFromPayload(form.getValues())).not.toHaveProperty(
      "carry_over_from_experiment_id",
    );
  });

  it("gives the server's words when it refuses", async () => {
    post.mockRejectedValue({
      response: {
        status: 400,
        data: {
          status: false,
          code: "invalid",
          message:
            "That experiment did not record its results per row, so every row runs.",
        },
      },
    });
    render(<Harness values={values()} />);
    await waitFor(() =>
      expect(line()).toMatch(/did not record its results per row/),
    );
  });

  it("says a failed count is a failed count", async () => {
    post.mockRejectedValue({ response: { status: 500, data: {} } });
    render(<Harness values={values()} />);
    await waitFor(() =>
      expect(line()).toMatch(/could not be counted, so every row runs/),
    );
  });

  it("says that nothing runs when every row is kept", async () => {
    post.mockResolvedValue(counted(variant(0, 4, 0)));
    render(<Harness values={values()} />);
    await waitFor(() =>
      expect(line()).toMatch(/Carry over 4 unchanged rows.*no row runs again/),
    );
  });

  it("never says that nothing runs while evaluations are charged", () => {
    // Expected answers is picked: every evaluation scores that column too.
    expect(allCarriedLine(values())).toMatch(
      /No run is repeated.*still score the Expected answers column.*charged/,
    );
    expect(allCarriedLine(values({ columnId: null }), "task")).toBe(
      "Nothing runs again: every task keeps its earlier result",
    );
  });

  it("turns off, and then every row runs", async () => {
    render(<Harness values={values()} />);
    await waitFor(() => expect(line()).toMatch(/Carry over 3/));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Carry over unchanged rows" }),
    );
    expect(line()).toMatch(/Carry over is off: all 4 rows run again/);
    expect(startFromPayload(form.getValues())).not.toHaveProperty(
      "carry_over_from_experiment_id",
    );
  });
});

describe("runs that differ", () => {
  // The first run keeps 3 of 4 rows, the second changed and runs all 4.
  const answer = counted(
    variant(0, 3, 1),
    variant(1, 0, 4, "the prompt or model settings changed"),
  );
  const two = values({
    promptConfig: [prompt(), prompt({ name: "Prompt B", _itemId: "b" })],
  });

  const count = async (vals) => {
    post.mockResolvedValue(answer);
    const { versions, savedVersions, runsCurrentRows } = wizardVersionsOf(
      h.list,
      true,
    );
    const { result } = renderHook(() =>
      useCarryPreview({
        values: vals,
        versions,
        savedVersions,
        runsCurrentRows,
        columns: COLUMNS,
        datasetId: DATASET,
      }),
    );
    expect(result.current.pending).toBe(true);
    await waitFor(() => expect(result.current.preview).not.toBeNull());
    expect(result.current.pending).toBe(false);
    return carryOf({
      values: vals,
      versions,
      savedVersions,
      currentRows: runsCurrentRows,
      history: [],
      preview: result.current.preview,
    });
  };

  it("counts and prices each run by its own rows", async () => {
    const carry = await count(two);
    expect(carry.rows).toEqual([1, 4]);
    expect(carry.attempts).toBe(5);
    expect(carry.text).toMatch(
      /Carry over 3 \/ 0 unchanged rows .*run 1 \/ 4 new rows × 2 runs × 1 trial = 5 attempts/,
    );
    expect(carry.text).toMatch(
      /B runs every row: the prompt or model settings changed\./,
    );

    const price = (rows, promptConfig = two.promptConfig) =>
      costLine({ promptConfig, rows, trials: 1, evals: [], history: [] });
    expect(price(carry.rows).total).toBeCloseTo(
      price(1, [two.promptConfig[0]]).total +
        price(4, [two.promptConfig[1]]).total,
      9,
    );
    expect(price(carry.rows).text).toMatch(/^5 prompt calls \(1 \/ 4 rows/);
    // One number still means the same rows for every run.
    expect(price(4).estimate.calls).toBe(8);
  });
});

describe("the preview build, whose versions have numbers", () => {
  it("still compares them", async () => {
    setLaunchOverrideForTest({ launch: false });
    h.launch = false;
    h.list = [
      { id: V1, number: 1 },
      { id: V2, number: 2 },
    ];
    const startFrom = { ...values().startFrom, versionId: null };
    render(
      <Harness
        values={values({ startFrom: { ...startFrom, versionNumber: 2 } })}
      />,
    );
    expect(line()).toMatch(/ran on this same dataset version/);
    cleanup();
    render(
      <Harness
        values={values({ startFrom: { ...startFrom, versionNumber: 1 } })}
      />,
    );
    await waitFor(() => expect(line()).toMatch(/Carry over 3 unchanged rows/));
  });
});
