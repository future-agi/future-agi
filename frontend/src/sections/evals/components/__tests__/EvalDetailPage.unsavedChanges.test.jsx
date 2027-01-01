import React, { forwardRef, useEffect, useImperativeHandle } from "react";
import PropTypes from "prop-types";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  update: vi.fn(),
  updateHookOptions: [],
  create: vi.fn(),
  run: vi.fn(),
  notify: vi.fn(),
  lastPlaygroundProps: null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));
vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));
vi.mock("../../hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({ data: mocks.data }),
  useUpdateEval: (_id, options) => {
    mocks.updateHookOptions.push(options);
    return { mutateAsync: mocks.update };
  },
  useDuplicateEval: () => ({}),
}));
vi.mock("../../hooks/useEvalVersions", () => ({
  useCreateEvalVersion: () => ({ mutateAsync: mocks.create }),
  useEvalVersions: () => ({ data: mocks.versions }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({}),
  useUpdateCompositeEval: () => ({}),
}));
vi.mock("src/utils/axios", () => ({ default: {}, endpoints: {} }));
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/resizablePanels/ResizablePanels", () => {
  const ResizablePanelsStub = ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  );
  ResizablePanelsStub.propTypes = {
    leftPanel: PropTypes.element,
    rightPanel: PropTypes.element,
  };
  return { default: ResizablePanelsStub };
});
vi.mock("../LLMPromptEditor", () => {
  const LLMPromptEditorStub = ({
    messages,
    onMessagesChange,
    onModelChange,
  }) => (
    <div>
      <textarea
        aria-label="Instructions"
        value={messages[0]?.content || ""}
        onChange={(e) =>
          onMessagesChange([
            { ...messages[0], content: e.target.value },
            ...messages.slice(1),
          ])
        }
      />
      <button type="button" onClick={() => onModelChange?.("gpt-4o")}>
        Switch model to gpt-4o
      </button>
      <button
        type="button"
        onClick={() =>
          onMessagesChange([
            ...messages,
            { role: "user", content: "Also verify {{extra_var}}" },
          ])
        }
      >
        Add user variable message
      </button>
    </div>
  );
  LLMPromptEditorStub.propTypes = {
    messages: PropTypes.array.isRequired,
    onMessagesChange: PropTypes.func.isRequired,
    onModelChange: PropTypes.func,
  };
  return { default: LLMPromptEditorStub };
});
vi.mock("../InstructionEditor", () => {
  const InstructionEditorStub = ({
    value,
    onChange,
    onActiveContextOptionsChange,
  }) => (
    <div>
      <textarea
        aria-label="Instructions"
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      <button
        type="button"
        onClick={() => onActiveContextOptionsChange?.(["span_context"])}
      >
        Select span context
      </button>
    </div>
  );
  InstructionEditorStub.propTypes = {
    value: PropTypes.string,
    onChange: PropTypes.func.isRequired,
    onActiveContextOptionsChange: PropTypes.func,
  };
  return { default: InstructionEditorStub };
});
vi.mock("../TestPlayground", () => {
  const TestPlaygroundStub = forwardRef(function TestPlaygroundStub(
    { onReadyChange, onTestResult, useWorkingCopy },
    ref,
  ) {
    mocks.lastPlaygroundProps = { useWorkingCopy };
    useEffect(() => {
      onReadyChange(true);
    }, [onReadyChange]);
    useImperativeHandle(ref, () => ({
      runTest: (...args) => mocks.run(...args),
    }));
    return (
      <>
        <button
          type="button"
          onClick={() =>
            onTestResult?.(true, {
              output: "Passed",
              ran_working_copy: true,
            })
          }
        >
          Trigger working copy result
        </button>
        <button
          type="button"
          onClick={() =>
            onTestResult?.(true, {
              output: "Passed",
              ran_working_copy: false,
            })
          }
        >
          Trigger saved version result
        </button>
        <button
          type="button"
          onClick={() => onTestResult?.(false, "Usage is paused")}
        >
          Trigger refused result
        </button>
      </>
    );
  });
  TestPlaygroundStub.propTypes = {
    onReadyChange: PropTypes.func,
    onTestResult: PropTypes.func,
    useWorkingCopy: PropTypes.bool,
  };
  return { default: TestPlaygroundStub };
});
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CodeEvalEditor", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../EvalUsageTab", () => ({ default: () => null }));
vi.mock("../VersionBadge", () => {
  const VersionBadgeStub = ({ version }) => (
    <span data-testid="version-badge">{version}</span>
  );
  VersionBadgeStub.propTypes = { version: PropTypes.string };
  return { default: VersionBadgeStub };
});
vi.mock("../BulkDeleteDialog", () => ({ default: () => null }));

const version = (id, number, isDefault = false) => ({
  id,
  version_number: number,
  is_default: isDefault,
  model: "turing_large",
  criteria: `Saved V${number}: check {{input}}`,
  config_snapshot: { model: "turing_large", output: "Pass/Fail" },
});

beforeEach(() => {
  vi.clearAllMocks();
  mocks.lastPlaygroundProps = null;
  mocks.updateHookOptions = [];
  window.history.replaceState({}, "", "/");
  mocks.versions = {
    versions: [version("v2", 2, true), version("v1", 1)],
  };
  mocks.data = {
    id: "eval-1",
    name: "Working copy eval",
    owner: "user",
    eval_type: "llm",
    instructions: "Draft working copy: check {{input}}",
    output_type: "pass_fail",
    pass_threshold: 0.5,
    current_version: "V2",
    has_unsaved_changes: false,
    description: "",
    tags: [],
    config: { model: "turing_large" },
  };
  mocks.update.mockResolvedValue({});
  mocks.create.mockResolvedValue({ id: "v3", version_number: 3 });
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
});

afterEach(() => vi.unstubAllGlobals());

describe("EvalDetailPage unsaved changes and working copy", () => {
  it("keeps the working copy, shows Unsaved changes, and enables Save Version across reload", () => {
    mocks.data.has_unsaved_changes = true;
    render(<EvalDetailPage />);

    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Draft working copy: check {{input}}",
    );
    expect(screen.getByTestId("unsaved-changes-badge")).toHaveTextContent(
      "Unsaved changes",
    );
    expect(
      screen.getByRole("button", { name: "Save Version" }),
    ).not.toBeDisabled();
    expect(mocks.lastPlaygroundProps?.useWorkingCopy).toBe(true);
  });

  it("enables Save Version while a choice is still being renamed", async () => {
    mocks.versions = { versions: [] };
    mocks.data = {
      ...mocks.data,
      output_type: "deterministic",
      choice_scores: { Yes: 1, No: 0 },
    };
    render(<EvalDetailPage />);
    const saveVersion = () =>
      screen.getByRole("button", { name: "Save Version" });
    expect(saveVersion()).toBeDisabled();
    // Changes made while the form is being filled in are not the user's.
    await act(() => new Promise((resolve) => setTimeout(resolve, 150)));

    fireEvent.change(screen.getAllByPlaceholderText("Choice name")[0], {
      target: { value: "Definitely" },
    });

    // No blur yet: the cursor is still in the field.
    expect(saveVersion()).toBeEnabled();
  });

  it("loads the default version cleanly when has_unsaved_changes is false", () => {
    mocks.data.has_unsaved_changes = false;
    render(<EvalDetailPage />);

    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Saved V2: check {{input}}",
    );
    expect(
      screen.queryByTestId("unsaved-changes-badge"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save Version" })).toBeDisabled();
  });

  it("keeps historical ?v=N view clean without mislabeling Unsaved changes", () => {
    mocks.data.has_unsaved_changes = true;
    window.history.replaceState({}, "", "/?v=1");
    render(<EvalDetailPage />);

    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Saved V1: check {{input}}",
    );
    expect(screen.getByTestId("version-badge")).toHaveTextContent("V1");
    expect(
      screen.queryByTestId("unsaved-changes-badge"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save Version" })).toBeDisabled();
  });

  it("does not enable working-copy mode or show Unsaved changes on system evals", () => {
    mocks.data.owner = "system";
    mocks.data.has_unsaved_changes = true;
    render(<EvalDetailPage />);

    expect(
      screen.queryByTestId("unsaved-changes-badge"),
    ).not.toBeInTheDocument();
    expect(mocks.lastPlaygroundProps?.useWorkingCopy).toBe(false);
  });

  it("announces working copy in the completion status when ran_working_copy is true", async () => {
    render(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Trigger working copy result" }),
    );
    expect(
      screen.getByText("Test completed (working copy)"),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Trigger saved version result" }),
    );
    expect(screen.getByText("Test completed")).toBeInTheDocument();
    expect(
      screen.queryByText("Test completed (working copy)"),
    ).not.toBeInTheDocument();
  });

  it("never calls a refused test completed, also not once its message is gone", () => {
    vi.useFakeTimers();
    try {
      render(<EvalDetailPage />);
      fireEvent.click(
        screen.getByRole("button", { name: "Trigger refused result" }),
      );
      expect(screen.getByText("Usage is paused")).toBeInTheDocument();
      expect(screen.queryByText("Test completed")).not.toBeInTheDocument();

      act(() => vi.advanceTimersByTime(7000));

      expect(screen.queryByText("Usage is paused")).not.toBeInTheDocument();
      expect(screen.queryByText("Test completed")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("disables Test Evaluation with a hint on a non-default historical ?v=N view", async () => {
    mocks.data.has_unsaved_changes = true;
    window.history.replaceState({}, "", "/?v=1");
    render(<EvalDetailPage />);

    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    expect(testButton).toBeDisabled();
    await userEvent.hover(testButton.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Open the working copy or restore this version to run a test.",
    );
    expect(mocks.update).not.toHaveBeenCalled();
    expect(mocks.run).not.toHaveBeenCalled();
  });

  it("clears ?v= query param and sends only diffs from the row when testing from a default viewed version", async () => {
    window.history.replaceState({}, "", "/?v=2");
    render(<EvalDetailPage />);

    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    expect(testButton).not.toBeDisabled();
    await userEvent.click(testButton);
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mocks.run).toHaveBeenCalled());
    expect(mocks.updateHookOptions).toContainEqual({ isDraft: true });
    expect(mocks.update).toHaveBeenCalledWith({
      instructions: "Saved V2: check {{input}}",
      messages: [{ role: "system", content: "Saved V2: check {{input}}" }],
      template_format: "mustache",
    });
    expect(new URLSearchParams(window.location.search).has("v")).toBe(false);
  });

  it("sends zero graded keys when Test Evaluation runs with no edits on an older template", async () => {
    mocks.data = {
      ...mocks.data,
      instructions: "Saved V2: check {{input}}",
      choices: ["Passed", "Failed"],
      choice_scores: null,
      has_unsaved_changes: false,
      config: {
        model: "turing_large",
        output: "Pass/Fail",
        rule_prompt: "Saved V2: check {{input}}",
      },
    };
    render(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mocks.run).toHaveBeenCalled());

    expect(mocks.updateHookOptions).toContainEqual({ isDraft: true });
    expect(mocks.update).toHaveBeenCalledWith({});
  });

  it("sends only the edited key on Test Evaluation and refreshes the baseline for a repeat Test", async () => {
    mocks.data = {
      ...mocks.data,
      instructions: "Saved V2: check {{input}}",
      has_unsaved_changes: false,
      config: {
        model: "turing_large",
        output: "Pass/Fail",
        rule_prompt: "Saved V2: check {{input}}",
      },
    };
    render(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Switch model to gpt-4o" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));
    expect(mocks.update).toHaveBeenNthCalledWith(1, { model: "gpt-4o" });

    // Finish the first test run so the Test Evaluation button re-enables.
    await userEvent.click(
      screen.getByRole("button", { name: "Trigger working copy result" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Test Evaluation" }),
      ).not.toBeDisabled(),
    );

    // Second Test without further edits diffs against the updated baseline.
    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(2));
    expect(mocks.update).toHaveBeenNthCalledWith(2, {});
  });

  it("sends instructions, messages, and template_format together when a non-system message adds a variable", async () => {
    mocks.data = {
      ...mocks.data,
      instructions: "Saved V2: check {{input}}",
      has_unsaved_changes: false,
      config: {
        model: "turing_large",
        output: "Pass/Fail",
        rule_prompt: "Saved V2: check {{input}}",
      },
    };
    render(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Add user variable message" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));

    expect(mocks.update).toHaveBeenCalledWith({
      instructions: "Saved V2: check {{input}}",
      messages: [
        { role: "system", content: "Saved V2: check {{input}}" },
        { role: "user", content: "Also verify {{extra_var}}" },
      ],
      template_format: "mustache",
    });
  });

  it("syncs server-merged auto-context flags on agent refetch so a second no-edit Test sends {}", async () => {
    const initialAgentRow = {
      id: "eval-agent-1",
      name: "Agent eval",
      owner: "user",
      eval_type: "agent",
      instructions: "Inspect {{input}}",
      model: "turing_large",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      current_version: "V1",
      has_unsaved_changes: false,
      description: "",
      tags: [],
      config: {
        eval_type_id: "AgentEvaluator",
        model: "turing_large",
        rule_prompt: "Inspect {{input}}",
        agent_mode: "agent",
        tools: {},
        knowledge_bases: [],
        data_injection: { variables_only: true },
        summary: { type: "concise" },
      },
    };
    mocks.versions = {
      versions: [
        {
          id: "v1",
          version_number: 1,
          is_default: true,
          model: "turing_large",
          criteria: "Inspect {{input}}",
          config_snapshot: { ...initialAgentRow.config },
        },
      ],
    };
    mocks.data = initialAgentRow;

    const { rerender } = render(<EvalDetailPage />);

    const instructionsInput = screen.getByLabelText("Instructions");
    await waitFor(() =>
      expect(instructionsInput).toHaveValue("Inspect {{input}}"),
    );
    // Let the initial-populate guard clear so the edit flips isDirty=true.
    await new Promise((resolve) => setTimeout(resolve, 120));
    fireEvent.change(instructionsInput, {
      target: { value: "Inspect {{row.x}}" },
    });

    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));
    expect(mocks.update).toHaveBeenNthCalledWith(1, {
      instructions: "Inspect {{row.x}}",
      template_format: "mustache",
    });

    await userEvent.click(
      screen.getByRole("button", { name: "Trigger working copy result" }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Test Evaluation" }),
      ).not.toBeDisabled(),
    );

    // Server refetches with auto-merged full_row replacing variables_only.
    mocks.data = {
      ...initialAgentRow,
      instructions: "Inspect {{row.x}}",
      has_unsaved_changes: true,
      config: {
        ...initialAgentRow.config,
        rule_prompt: "Inspect {{row.x}}",
        data_injection: { full_row: true },
      },
    };
    rerender(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(2));
    expect(mocks.update).toHaveBeenNthCalledWith(2, {});
  });

  it("does not clobber manual contextOptions edits when an agent refetch changes data_injection", async () => {
    const initialAgentRow = {
      id: "eval-agent-2",
      name: "Agent eval manual context",
      owner: "user",
      eval_type: "agent",
      instructions: "Inspect {{input}}",
      model: "turing_large",
      output_type: "pass_fail",
      pass_threshold: 0.5,
      current_version: "V1",
      has_unsaved_changes: true,
      description: "",
      tags: [],
      config: {
        eval_type_id: "AgentEvaluator",
        model: "turing_large",
        rule_prompt: "Inspect {{input}}",
        agent_mode: "agent",
        tools: {},
        knowledge_bases: [],
        data_injection: { variables_only: true },
        summary: { type: "concise" },
      },
    };
    mocks.versions = { versions: [] };
    mocks.data = initialAgentRow;

    const { rerender } = render(<EvalDetailPage />);

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Inspect {{input}}",
      ),
    );
    await new Promise((resolve) => setTimeout(resolve, 120));

    await userEvent.click(
      screen.getByRole("button", { name: "Select span context" }),
    );

    // Refetch arrives with a different server data_injection while user's edit is unsaved.
    mocks.data = {
      ...initialAgentRow,
      config: {
        ...initialAgentRow.config,
        data_injection: { full_row: true },
      },
    };
    rerender(<EvalDetailPage />);

    await userEvent.click(
      screen.getByRole("button", { name: "Test Evaluation" }),
    );
    await waitFor(() => expect(mocks.update).toHaveBeenCalledTimes(1));
    expect(mocks.update).toHaveBeenCalledWith({
      data_injection: { span_context: true },
    });
  });
});
