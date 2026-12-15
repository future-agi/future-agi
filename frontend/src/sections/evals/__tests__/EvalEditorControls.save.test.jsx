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
    get: vi.fn(async () => ({ data: { result: {} } })),
    post: vi.fn(async () => ({ data: { result: {} } })),
    patch: vi.fn(async () => ({ data: { result: {} } })),
  },
  endpoints: {},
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
vi.mock("../components/FewShotExamples", () => ({ default: () => null }));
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

  it("persists structured few-shot examples, temperature, and max_tokens on EvalDetailPage Save Version", async () => {
    render(<EvalDetailPage />);
    await finishPopulation();

    // Add a structured positive few-shot example
    fireEvent.click(screen.getByRole("button", { name: /Add example/i }));
    fireEvent.change(screen.getByLabelText(/Example 1 input/i), {
      target: { value: "Summarize doc" },
    });
    fireEvent.change(screen.getByLabelText(/Example 1 output/i), {
      target: { value: "Accurate summary" },
    });
    fireEvent.change(screen.getByLabelText(/Example 1 rationale/i), {
      target: { value: "Grounded in source" },
    });

    // Configure temperature and max tokens in PromptOutputControls
    fireEvent.change(screen.getByLabelText(/Temperature/i), {
      target: { value: "0.3" },
    });
    fireEvent.change(screen.getByLabelText(/Max tokens/i), {
      target: { value: "768" },
    });

    const saveBtn = screen.getByRole("button", { name: "Save Version" });
    expect(saveBtn).toBeEnabled();
    await act(async () => {
      fireEvent.click(saveBtn);
    });

    expect(state.updateEval.mutateAsync).toHaveBeenCalledTimes(1);
    const updateBody = state.updateEval.mutateAsync.mock.calls[0][0];
    expect(updateBody.temperature).toBe(0.3);
    expect(updateBody.max_tokens).toBe(768);
    expect(updateBody.few_shot_examples).toEqual([
      { id: "ds-existing", name: "Existing FewShot DS" },
      {
        input: "Summarize doc",
        output: "Accurate summary",
        verdict: "pass",
        score: 1,
        label: "positive",
        rationale: "Grounded in source",
      },
    ]);

    expect(state.createVersion.mutateAsync).toHaveBeenCalledTimes(1);
    const snapshot = state.createVersion.mutateAsync.mock.calls[0][0].config_snapshot;
    expect(snapshot.temperature).toBe(0.3);
    expect(snapshot.max_tokens).toBe(768);
    expect(snapshot.few_shot_examples).toEqual(updateBody.few_shot_examples);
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
