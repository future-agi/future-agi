/* eslint-disable react/prop-types */
import React from "react";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithQueryClient as render } from "./renderWithQueryClient";
import EvalDetailPage from "../components/EvalDetailPage";
import CompositeDetailPanel from "../components/CompositeDetailPanel";

const state = vi.hoisted(() => ({
  detail: null,
  versions: { versions: [] },
  // GetDatasetsView (futureagi/model_hub/views/develop_dataset.py).
  datasets: {
    datasets: [
      {
        id: "ds-existing",
        name: "Existing FewShot DS",
        number_of_datapoints: 4,
        number_of_experiments: 0,
        number_of_optimisations: 0,
        derived_datasets: 0,
        created_at: "2026-01-01 00:00",
        dataset_type: "GenerativeLLM",
        source: "build",
        updated_at: "2026-01-01T00:00:00Z",
      },
    ],
    total_pages: 1,
    total_count: 1,
  },
  updateEval: { mutateAsync: vi.fn(async () => ({})), isPending: false },
  createVersion: {
    mutateAsync: vi.fn(async () => ({ id: "v2", version_number: 2 })),
    isPending: false,
  },
  idleMutation: { mutateAsync: vi.fn(), isPending: false },
  snackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async (url) =>
      url === "/model-hub/develops/get-datasets/"
        ? { data: { status: true, result: state.datasets } }
        : { data: { result: {} } },
    ),
    post: vi.fn(async () => ({ data: { result: {} } })),
    patch: vi.fn(async () => ({ data: { result: {} } })),
  },
  endpoints: {
    develop: { getDatasets: () => "/model-hub/develops/get-datasets/" },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));
vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: state.snackbar }),
}));
vi.mock("../hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({ data: state.detail, isLoading: false }),
  useUpdateEval: () => state.updateEval,
  useDuplicateEval: () => state.idleMutation,
}));
vi.mock("../hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({ data: state.versions }),
  useCreateEvalVersion: () => state.createVersion,
}));
vi.mock("../hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({ data: null }),
  useUpdateCompositeEval: () => state.idleMutation,
}));
vi.mock("../hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenSchemas: () => ({}),
  useCompositeChildrenUnionKeys: () => [],
}));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  ),
}));
vi.mock("../components/LLMPromptEditor", () => ({
  default: ({ messages, onMessagesChange }) => (
    <textarea
      aria-label="LLM Prompt"
      value={messages?.[0]?.content || ""}
      onChange={(e) =>
        onMessagesChange([{ role: "system", content: e.target.value }])
      }
    />
  ),
}));
vi.mock("../components/TestPlayground", () => {
  const Mock = React.forwardRef(() => null);
  Mock.displayName = "TestPlaygroundMock";
  return { default: Mock };
});
vi.mock("../components/ModelSelector", () => ({
  default: () => null,
  FAGI_MODEL_VALUES: new Set(["turing_large"]),
  JEV_MODEL_VALUES: new Set(["jev-latest"]),
}));
vi.mock("../components/EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../components/EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../components/EvalUsageTab", () => ({ default: () => null }));
vi.mock("../components/BulkDeleteDialog", () => ({ default: () => null }));
vi.mock("../components/VersionBadge", () => ({ default: () => null }));
vi.mock("../types/TypedEvalDetail", () => ({ default: () => null }));
vi.mock("../alignment/AgreementTab", () => ({ default: () => null }));
vi.mock("src/sections/common/EvalPicker/EvalPickerDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

const finishPopulation = () =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(150);
  });

describe("E731-6 EvalDetailPage & CompositeDetailPanel save integration", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    state.detail = {
      id: "llm-eval-1",
      name: "faithfulness_judge",
      owner: "user",
      eval_type: "llm",
      output_type: "pass_fail",
      instructions: "Judge faithfulness of {{output}}",
      config: {
        rule_prompt: "Judge faithfulness of {{output}}",
        messages: [{ role: "system", content: "Judge faithfulness of {{output}}" }],
        few_shot_examples: [{ id: "ds-existing", name: "Existing FewShot DS" }],
      },
    };
    state.versions = { versions: [] };
  });

  afterEach(() => {
    cleanup();
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it.each(["llm", "agent"])(
    "saves an added example with its verdict on an %s judge, and refuses an unfinished one",
    async (evalType) => {
      state.detail.eval_type = evalType;
      const dataset = state.detail.config.few_shot_examples[0];
      render(<EvalDetailPage />);
      await finishPopulation();

      fireEvent.click(screen.getByRole("button", { name: /Add example/i }));
      fireEvent.click(
        screen.getByRole("button", { name: "Mark example 1 negative" }),
      );
      fireEvent.change(screen.getByLabelText("Example 1 input"), {
        target: { value: "Capital of France?" },
      });
      const save = () =>
        act(async () => {
          fireEvent.click(screen.getByRole("button", { name: "Save Version" }));
        });
      await save();
      expect(state.updateEval.mutateAsync).not.toHaveBeenCalled();
      expect(state.snackbar).toHaveBeenCalledWith(
        "Few-shot example 1: Output or expected output is required",
        { variant: "error" },
      );

      fireEvent.change(screen.getByLabelText("Example 1 output"), {
        target: { value: "Berlin" },
      });
      fireEvent.change(screen.getByLabelText("Example 1 expected output"), {
        target: { value: "Paris" },
      });
      fireEvent.change(screen.getByLabelText("Example 1 rationale"), {
        target: { value: "Wrong city" },
      });
      await save();
      expect(
        state.updateEval.mutateAsync.mock.calls[0][0].few_shot_examples,
      ).toEqual([
        dataset,
        {
          input: "Capital of France?",
          output: "Berlin",
          expected_output: "Paris",
          verdict: "fail",
          score: 0,
          label: "negative",
          rationale: "Wrong city",
        },
      ]);
    },
  );

  it("shows stored examples with a verdict in the editor, and Save Version keeps every one as it is", async () => {
    // The detail answer returns config.few_shot_examples as stored
    // (EvalDetailResponse.config): what the API or an earlier save wrote.
    const stored = [
      { id: "ds-existing", name: "Existing FewShot DS" },
      { input: "Summarize doc", output: "Accurate summary", score: "Passed" },
      {
        input: "Capital of France?",
        output: "Berlin",
        verdict: "fail",
        score: 0,
        label: "negative",
        expected_output: "Paris",
        rationale: "Wrong city",
      },
    ];
    state.detail.config.few_shot_examples = stored;
    render(<EvalDetailPage />);
    await finishPopulation();

    expect(screen.getByLabelText("Example 1 output")).toHaveValue("Berlin");
    expect(screen.getByLabelText("Example 1 rationale")).toHaveValue(
      "Wrong city",
    );
    // The plain example stays in the selector, and is no example to judge.
    expect(screen.getByText("Summarize doc")).toBeInTheDocument();
    expect(screen.queryByTestId("few-shot-example-2")).toBeNull();

    fireEvent.change(screen.getByLabelText("LLM Prompt"), {
      target: { value: "Judge strictly the faithfulness of {{output}}" },
    });

    const saveBtn = screen.getByRole("button", { name: "Save Version" });
    expect(saveBtn).toBeEnabled();
    await act(async () => {
      fireEvent.click(saveBtn);
    });

    expect(state.updateEval.mutateAsync).toHaveBeenCalledTimes(1);
    const updateBody = state.updateEval.mutateAsync.mock.calls[0][0];
    expect(updateBody.few_shot_examples).toEqual(stored);

    expect(state.createVersion.mutateAsync).toHaveBeenCalledTimes(1);
    const snapshot = state.createVersion.mutateAsync.mock.calls[0][0].config_snapshot;
    expect(snapshot.few_shot_examples).toEqual(stored);
  });

  it("lists stored examples without a dataset, and a removed one is left out of the save", async () => {
    // Literal examples as the API stores them (few_shot_examples in
    // futureagi/model_hub/types.py), next to one the web app wrote.
    const dataset = { id: "ds-existing", name: "Existing FewShot DS" };
    const removed = { input: "Summarize doc", output: "Accurate summary" };
    const kept = {
      input: "Capital of France?",
      output: "Berlin",
      score: "Failed",
    };
    state.detail.config.few_shot_examples = [dataset, removed, kept];
    render(<EvalDetailPage />);
    await finishPopulation();

    expect(screen.getByText("Existing FewShot DS")).toBeInTheDocument();
    expect(screen.getByText("Capital of France?")).toBeInTheDocument();
    fireEvent.keyUp(
      screen.getByText("Summarize doc").closest(".MuiChip-root"),
      { key: "Delete" },
    );
    expect(screen.queryByText("Summarize doc")).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save Version" }));
    });

    const updateBody = state.updateEval.mutateAsync.mock.calls[0][0];
    expect(updateBody.few_shot_examples).toEqual([dataset, kept]);
    const version = state.createVersion.mutateAsync.mock.calls[0][0];
    expect(version.config_snapshot.few_shot_examples).toEqual([dataset, kept]);
  });

  it("wires CompositeWeightsEditor into CompositeDetailPanel with live percentages and E735-4 omitted-weight preservation", () => {
    const onChildWeightsChange = vi.fn();
    const children = [
      { child_id: "c1", child_name: "Accuracy", order: 0, weight: 3 },
      { child_id: "c2", child_name: "Tone", order: 1, weight: 1 },
    ];

    render(
      <CompositeDetailPanel
        name="quality_gate"
        description="Checks quality"
        aggregationEnabled={true}
        aggregationFunction="weighted_avg"
        children={children}
        childWeights={{ c1: 3 }}
        editable={true}
        onChildWeightsChange={onChildWeightsChange}
      />,
    );

    expect(screen.getByTestId("composite-weights-editor")).toBeInTheDocument();
    expect(screen.getByText("75.0%")).toBeInTheDocument();
    expect(screen.getByText("25.0%")).toBeInTheDocument();

    // Editing c1 keeps c2 omitted (E735-4!)
    fireEvent.change(screen.getByLabelText(/Weight for Accuracy/i), {
      target: { value: "5" },
    });
    expect(onChildWeightsChange).toHaveBeenLastCalledWith({ c1: 5 });

    // Normalize to 100% emits exact normalized map summing to 1.0
    fireEvent.click(screen.getByRole("button", { name: /Normalize to 100%/i }));
    expect(onChildWeightsChange).toHaveBeenLastCalledWith({ c1: 0.75, c2: 0.25 });
  });
});
