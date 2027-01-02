// An evaluator that needs an expected answer keeps the column the person (or
// the same-name match) chose, asks for one when there is none, and never reads
// a Run prompt baseline as the expected answer. The real step and form run;
// the evaluator drawer hands over what the test sets.
import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import EvaluationStepExperimentCreation from "../StepperComponentExperiment/EvaluationStepExperimentCreation";
import { remapReference } from "../readsOnSampleModel";
import { evaluationIssues } from "../stepIssues";

const h = vi.hoisted(() => ({ picked: null, columns: [], template: null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
/* eslint-disable react/prop-types -- test stub */
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: ({ open, onEvalAdded }) =>
    open ? (
      <button onClick={() => onEvalAdded(h.picked)}>Save evaluator</button>
    ) : null,
}));
/* eslint-enable react/prop-types */
vi.mock("../StepperComponentExperiment/DraftJudgeDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvalHandoffs/AddEvalGroupButton", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/DecisionJudges/DecisionCallPanel", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({ data: null }),
  evalDetailQuery: (id) => ({
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- test stub
    queryKey: ["evals", "detail", id],
    queryFn: async () => h.template,
  }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ dataset: null }),
}));
vi.mock("src/sections/common/RunSettings/modelCapabilities", () => ({
  useJudgeMediaWarnings: () => [],
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunEvaluationStore: (select) => select({ setOpenRunEvaluation: () => {} }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSetStore: (select) => select({ sets: {} }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/useUnsavedSelection",
  () => ({
    useUnsavedSelection: () => ({ sentence: null, saveLabel: "Save" }),
  }),
);
vi.mock("src/sections/develop-detail/DataTab/Versions/selectedSample", () => ({
  useSelectedSampleContext: () => ({
    datasetId: "dataset-1",
    columns: h.columns,
    rows: [],
    exampleCount: 3,
    sampleRow: null,
    sampleRowLabel: "Row 1",
    versions: [],
  }),
}));

const own = (id, name) => ({ id, name, origin_type: "others" });
const QUESTION = own("question-id", "question");
const ANSWER = own("answer-id", "Answer");
const MODEL_A = {
  id: "model-a-id",
  name: "Model A",
  origin_type: "run_prompt",
};

let form;
function Host({ evals, columnId }) {
  form = useForm({
    defaultValues: {
      userEvalMetrics: evals,
      columnId,
      splitIds: [],
      rowIds: [],
      promptConfig: [],
    },
  });
  return <EvaluationStepExperimentCreation control={form.control} />;
}
Host.propTypes = { evals: PropTypes.array, columnId: PropTypes.string };

let client;
const open = ({ evals = [], columnId = null } = {}) =>
  render(
    <QueryClientProvider client={client}>
      <Host evals={evals} columnId={columnId} />
    </QueryClientProvider>,
  );
const mappingNow = () => form.getValues("userEvalMetrics.0.config.mapping");
const embeddingSimilarity = {
  templateId: "tpl-embedding",
  name: "embedding_similarity",
  evalType: "code",
  requiredKeys: ["output", "expected"],
  config: {},
};
const add = (picked = embeddingSimilarity) => {
  h.picked = picked;
  fireEvent.click(screen.getByRole("button", { name: "Add evaluation" }));
  fireEvent.click(screen.getByRole("button", { name: "Save evaluator" }));
};

beforeEach(() => {
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.columns = [QUESTION, ANSWER];
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("the expected column of an evaluator, with no column on the Data step", () => {
  it("keeps the column chosen with the pencil", () => {
    open({
      evals: [
        {
          name: "Embedding similarity",
          templateId: "tpl-embedding",
          config: { mapping: { output: "output", expected: null } },
        },
      ],
    });
    h.picked = {
      ...embeddingSimilarity,
      mapping: { output: "Output", expected: "Answer" },
    };
    fireEvent.click(screen.getByRole("button", { name: "Edit evaluation" }));
    fireEvent.click(screen.getByRole("button", { name: "Save evaluator" }));
    expect(mappingNow()).toEqual({ output: "output", expected: "answer-id" });
    expect(evaluationIssues(form.getValues())).toEqual([]);
  });

  it("keeps the same-name column that Add found", () => {
    h.columns = [QUESTION, own("expected-id", "expected")];
    open();
    add();
    expect(mappingNow()).toEqual({ output: "output", expected: "expected-id" });
    expect(evaluationIssues(form.getValues())).toEqual([]);
  });

  // The built-in evaluators' own inputs and descriptions.
  it.each([
    [
      "expected",
      "Measures the cosine semantic similarity between the generated text and the reference text.",
      [own("other-id", "reference"), own("same-id", "expected")],
    ],
    [
      "reference",
      "Computes a rouge score between the expected gold answer and the model output.",
      [own("other-id", "expected"), own("same-id", "reference")],
    ],
    [
      "expected_response",
      "Evaluates the similarity between the expected and actual responses",
      [own("other-id", "expected"), own("same-id", "Expected response")],
    ],
  ])(
    "keeps the same-name column for %s when the description names another one",
    (input, description, columns) => {
      h.columns = columns;
      open();
      add({
        ...embeddingSimilarity,
        requiredKeys: ["output", input],
        description,
      });
      expect(mappingNow()).toEqual({ output: "output", [input]: "same-id" });
    },
  );

  it("reads the column the description names when none has the input's name", () => {
    h.columns = [QUESTION, own("calls-id", "expected_tool_calls")];
    open();
    add({
      ...embeddingSimilarity,
      description: "Match between the tool calls made and expected_tool_calls.",
    });
    expect(mappingNow()).toEqual({ output: "output", expected: "calls-id" });
  });

  it("asks for a column when Add found none", () => {
    open();
    add();
    expect(mappingNow()).toEqual({ output: "output", expected: null });
    expect(screen.getByTestId("eval-no-column-chosen")).toHaveTextContent(
      "No column chosen",
    );
    expect(evaluationIssues(form.getValues())).toEqual([
      expect.stringMatching(/: choose a column for expected$/),
    ]);
  });
});

describe("a column chosen on the Data step", () => {
  const description =
    "Measures the cosine semantic similarity between the generated text and the reference text.";

  it("is not replaced by a column that is only a word of the description", () => {
    h.columns = [own("gold-id", "gold"), own("reference-id", "reference")];
    open({ columnId: "gold-id" });
    add({ ...embeddingSimilarity, description });
    expect(mappingNow()).toEqual({ output: "output", expected: "gold-id" });
  });

  it("gives way to a column the description clearly names", () => {
    h.columns = [
      own("gold-id", "gold"),
      own("calls-id", "expected_tool_calls"),
    ];
    open({ columnId: "gold-id" });
    add({
      ...embeddingSimilarity,
      description: "Match between the tool calls made and expected_tool_calls.",
    });
    expect(mappingNow()).toEqual({ output: "output", expected: "calls-id" });
  });

  it("with none chosen, that word's column fills the empty input", () => {
    h.columns = [QUESTION, own("reference-id", "reference")];
    open();
    add({ ...embeddingSimilarity, description });
    expect(mappingNow()).toEqual({
      output: "output",
      expected: "reference-id",
    });
  });
});

describe("a Run prompt column as the baseline", () => {
  it("is not taken as the expected answer when an evaluator is added", () => {
    h.columns = [QUESTION, ANSWER, MODEL_A];
    open({ columnId: "model-a-id" });
    add();
    expect(mappingNow()).toEqual({ output: "output", expected: null });
  });

  it("leaves every expected mapping unchanged when it is chosen or left", () => {
    const columns = [QUESTION, ANSWER, MODEL_A];
    const evals = [
      { name: "A", config: { mapping: { expected: "answer-id" } } },
      { name: "B", config: { mapping: { expected: null } } },
    ];
    expect(remapReference(evals, "answer-id", "model-a-id", columns)).toBe(
      evals,
    );
    const next = remapReference(evals, "model-a-id", "question-id", columns);
    expect(next.map((e) => e.config.mapping.expected)).toEqual([
      "answer-id",
      "question-id",
    ]);
  });
});

describe("Add on a person's own code evaluation, which the list names no inputs for", () => {
  const row = {
    id: "tpl-code",
    templateId: "tpl-code",
    name: "exact_match",
    evalType: "code",
    requiredKeys: [],
    config: {},
  };
  beforeEach(() => {
    const code =
      "def evaluate(output=None, expected=None, **kwargs):\n    return 1";
    h.template = {
      id: "tpl-code",
      eval_type: "code",
      owner: "user",
      code,
      code_language: "python",
      required_keys: [],
      config: { code, language: "python", required_keys: [] },
    };
  });

  it("maps the expected column its code reads", async () => {
    h.columns = [QUESTION, own("expected-id", "expected")];
    open();
    add(row);
    await waitFor(() =>
      expect(mappingNow()).toEqual({
        output: "output",
        expected: "expected-id",
      }),
    );
    expect(evaluationIssues(form.getValues())).toEqual([]);
  });

  it("asks for a column when the dataset has none for it", async () => {
    open();
    add(row);
    await waitFor(() =>
      expect(mappingNow()).toEqual({ output: "output", expected: null }),
    );
    expect(evaluationIssues(form.getValues())).toEqual([
      expect.stringMatching(/: choose a column for expected$/),
    ]);
  });
});
