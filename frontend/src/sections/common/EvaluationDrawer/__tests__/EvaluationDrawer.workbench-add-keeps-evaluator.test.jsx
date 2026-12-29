// Adding an evaluation to a prompt saves the chosen name, model and settings
// for that prompt only. It never writes to the shared evaluation: that write
// once stored empty code over an own code evaluation, and a built-in one, which
// cannot be written, could not be added after any change.
import React from "react";
import { createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import EvaluationDrawer from "../EvaluationDrawer";

const mocks = vi.hoisted(() => ({
  picker: null,
  list: { data: { evals: [] }, isLoading: false },
  store: { pendingEditEvalId: null, clearPendingEditEval: () => {} },
}));

vi.mock("src/utils/axios", async (original) => {
  const answer = () => vi.fn(async () => ({ data: { result: {} } }));
  return {
    ...(await original()),
    default: {
      get: answer(),
      post: answer(),
      put: answer(),
      patch: answer(),
    },
  };
});
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: (props) => {
    mocks.picker = props;
    return null;
  },
}));
vi.mock("../getEvalsList", () => ({
  useEvalsList: () => mocks.list,
  getUserEvalListKey: () => ["saved-evals"],
}));
vi.mock("../EvaluationsSelectionGrid", () => ({ default: () => null }));
vi.mock("../SavedEvalsList", () => ({ default: () => null }));
vi.mock("../SavedEvalsSkeleton", () => ({ default: () => null }));
vi.mock("../DeleteEval", () => ({ default: () => null }));
vi.mock("../RunEvals", () => ({ default: () => null }));
vi.mock("../CustomEvalsForm", () => ({ default: () => null }));
vi.mock("../EvaluationMappingForm", () => ({ default: () => null }));
vi.mock("../CreateEvaluationGroupDrawer", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("@iconify/react", async (original) => ({
  ...(await original()),
  Icon: () => null,
}));
vi.mock("src/sections/evals/store/useEvalStore", () => ({
  resetEvalStore: () => {},
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunEvaluationStore: Object.assign((select) => select(mocks.store), {
    getState: () => mocks.store,
  }),
}));
vi.mock(
  "src/sections/workbench/createPrompt/Evaluation/context/WorkbenchEvaluationContext",
  () => ({
    useWorkbenchEvaluationContext: () => ({ versions: ["prompt-v1"] }),
  }),
);
vi.mock("src/hooks/use-drawer-stack", () => ({
  useDrawerCovered: () => false,
  coveredDrawerSx: () => ({}),
}));

beforeEach(() => {
  mocks.picker = null;
  vi.clearAllMocks();
});

async function addToPrompt(selection) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <EvaluationDrawer
        open
        id="prompt-1"
        module="workbench"
        onClose={() => {}}
        allColumns={[]}
        listComponent={<div />}
      />
    </QueryClientProvider>,
    { theme: createTheme({ customShadows: { drawer: "none" } }) },
  );
  await waitFor(() => expect(mocks.picker?.source).toBe("workbench"));
  await act(async () => {
    await mocks.picker.onEvalAdded({
      templateId: "template-1",
      mapping: { output: "output_prompt" },
      config: {},
      templateType: "single",
      versionId: null,
      isDirty: true,
      ...selection,
    });
  });
}

const OWN_CODE = {
  name: "renamed-code-eval",
  evalType: "code",
  model: "",
  // The picker hands a code evaluation's code back in config only.
  instructions: "",
  config: { code: "function evaluate() {}", language: "javascript" },
  evalTemplate: { id: "template-1", owner: "user", eval_type: "code" },
  pass_threshold: 0.9,
  params: { max_words: 25 },
};
const BUILT_IN = {
  name: "short-toxicity",
  evalType: "llm",
  model: "gpt-4o-mini",
  instructions: "Is {{output}} toxic?",
  evalTemplate: { id: "template-1", owner: "system", eval_type: "llm" },
  pass_threshold: 0.7,
};
const COMPOSITE = {
  name: "renamed-composite",
  templateType: "composite",
  composite_weight_overrides: { "child-1": 2 },
};

describe("adding a changed evaluation to a prompt", () => {
  it.each([
    ["an own code evaluation", OWN_CODE],
    ["a built-in evaluation", BUILT_IN],
    ["a composite evaluation", COMPOSITE],
    ["a saved built-in evaluation", { ...BUILT_IN, userEvalId: "saved-1" }],
  ])("saves %s for the prompt only", async (_label, selection) => {
    await addToPrompt(selection);

    expect(axios.put).not.toHaveBeenCalled();
    expect(axios.patch).not.toHaveBeenCalled();
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(
      endpoints.develop.runPrompt.createOrUpdateEvalConfig("prompt-1"),
    );
    expect(body).toMatchObject({ id: "template-1", name: selection.name });
    expect(body).not.toHaveProperty("pinned_version_id");
    expect(body.user_eval_id).toBe(selection.userEvalId);
  });

  it("sends the changed model and settings with the prompt's evaluation", async () => {
    await addToPrompt(BUILT_IN);

    expect(axios.post.mock.calls[0][1]).toMatchObject({
      model: "gpt-4o-mini",
      config: { run_config: { model: "gpt-4o-mini", pass_threshold: 0.7 } },
    });
  });

  it("keeps the version saved with Save version", async () => {
    await addToPrompt({
      ...OWN_CODE,
      isDirty: false,
      versionId: "version-2",
      pinned_version_id: "version-2",
    });

    expect(axios.put).not.toHaveBeenCalled();
    expect(axios.post.mock.calls[0][1]).toMatchObject({
      pinned_version_id: "version-2",
      config: { params: { max_words: 25 } },
    });
  });
});
