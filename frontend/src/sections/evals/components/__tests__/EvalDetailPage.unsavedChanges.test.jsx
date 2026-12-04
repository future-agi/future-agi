import React, { forwardRef, useEffect, useImperativeHandle } from "react";
import PropTypes from "prop-types";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  update: vi.fn(),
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
  useUpdateEval: () => ({ mutateAsync: mocks.update }),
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
  const LLMPromptEditorStub = ({ messages, onMessagesChange }) => (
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
  );
  LLMPromptEditorStub.propTypes = {
    messages: PropTypes.array.isRequired,
    onMessagesChange: PropTypes.func.isRequired,
  };
  return { default: LLMPromptEditorStub };
});
vi.mock("../InstructionEditor", () => {
  const InstructionEditorStub = ({ value, onChange }) => (
    <textarea
      aria-label="Instructions"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  );
  InstructionEditorStub.propTypes = {
    value: PropTypes.string,
    onChange: PropTypes.func.isRequired,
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

  it("clears ?v= query param when Test Evaluation persists a working copy", async () => {
    window.history.replaceState({}, "", "/?v=2");
    render(<EvalDetailPage />);

    const testButton = screen.getByRole("button", { name: "Test Evaluation" });
    expect(testButton).not.toBeDisabled();
    await userEvent.click(testButton);
    await waitFor(() => expect(mocks.update).toHaveBeenCalled());
    await waitFor(() => expect(mocks.run).toHaveBeenCalled());
    expect(new URLSearchParams(window.location.search).has("v")).toBe(false);
  });
});
