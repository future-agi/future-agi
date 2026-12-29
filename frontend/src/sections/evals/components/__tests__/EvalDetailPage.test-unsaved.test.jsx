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
    </div>
  );
  LLMPromptEditorStub.propTypes = {
    messages: PropTypes.array.isRequired,
    onMessagesChange: PropTypes.func.isRequired,
    onModelChange: PropTypes.func,
  };
  return { default: LLMPromptEditorStub };
});
vi.mock("../CodeEvalEditor", () => {
  const CodeEvalEditorStub = ({ code, onCodeChange }) => (
    <textarea
      aria-label="Code"
      value={code}
      onChange={(e) => onCodeChange(e.target.value)}
    />
  );
  CodeEvalEditorStub.propTypes = {
    code: PropTypes.string,
    onCodeChange: PropTypes.func.isRequired,
  };
  return { default: CodeEvalEditorStub };
});
vi.mock("../InstructionEditor", () => ({ default: () => null }));
vi.mock("../TestPlayground", () => {
  const TestPlaygroundStub = forwardRef(function TestPlaygroundStub(
    { onReadyChange, unsavedDefinition, unsavedChanges },
    ref,
  ) {
    mocks.lastPlaygroundProps = { unsavedDefinition, unsavedChanges };
    useEffect(() => {
      onReadyChange(true);
    }, [onReadyChange]);
    useImperativeHandle(ref, () => ({
      runTest: (...args) => mocks.run(...args),
    }));
    return null;
  });
  TestPlaygroundStub.propTypes = {
    onReadyChange: PropTypes.func,
    unsavedDefinition: PropTypes.object,
    unsavedChanges: PropTypes.bool,
  };
  return { default: TestPlaygroundStub };
});
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../EvalUsageTab", () => ({ default: () => null }));
vi.mock("../VersionBadge", () => ({ default: () => null }));
vi.mock("../BulkDeleteDialog", () => ({ default: () => null }));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.lastPlaygroundProps = null;
  window.history.replaceState({}, "", "/");
  mocks.versions = { versions: [] };
  mocks.data = {
    id: "eval-1",
    name: "Editable eval",
    owner: "user",
    eval_type: "llm",
    instructions: "Saved: check {{input}}",
    output_type: "pass_fail",
    pass_threshold: 0.5,
    current_version: "V1",
    has_unsaved_changes: false,
    description: "",
    tags: [],
    config: { model: "turing_large", rule_prompt: "Saved: check {{input}}" },
  };
  mocks.update.mockResolvedValue({});
});

afterEach(() => vi.unstubAllGlobals());

describe("EvalDetailPage unsavedDefinition wiring", () => {
  it("passes the edited model and instructions in unsavedDefinition to TestPlayground", async () => {
    render(<EvalDetailPage />);

    expect(mocks.lastPlaygroundProps?.unsavedDefinition).toEqual(
      expect.objectContaining({
        model: "turing_large",
        instructions: "Saved: check {{input}}",
      }),
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Switch model to gpt-4o" }),
    );

    await waitFor(() =>
      expect(mocks.lastPlaygroundProps?.unsavedDefinition).toEqual(
        expect.objectContaining({
          model: "gpt-4o",
          instructions: "Saved: check {{input}}",
        }),
      ),
    );
  });

  it("omits model and instructions from unsavedDefinition for code evaluations", async () => {
    mocks.data = {
      ...mocks.data,
      eval_type: "code",
      code: "def evaluate(input): return True",
      code_language: "python",
      has_unsaved_changes: true,
      config: {
        eval_type_id: "CustomCodeEval",
        code: "def evaluate(input): return True",
        language: "python",
      },
    };
    render(<EvalDetailPage />);

    await waitFor(() =>
      expect(mocks.lastPlaygroundProps?.unsavedDefinition).toEqual(
        expect.objectContaining({
          code: "def evaluate(input): return True",
          code_language: "python",
        }),
      ),
    );
    expect(mocks.lastPlaygroundProps.unsavedDefinition).not.toHaveProperty(
      "model",
    );
    expect(mocks.lastPlaygroundProps.unsavedDefinition).not.toHaveProperty(
      "instructions",
    );
  });

  it("passes null unsavedDefinition for read-only system evaluations and historical versions", () => {
    mocks.data = {
      ...mocks.data,
      owner: "system",
      has_unsaved_changes: true,
    };
    const { unmount } = render(<EvalDetailPage />);
    expect(mocks.lastPlaygroundProps?.unsavedDefinition).toBeNull();
    unmount();

    mocks.data = {
      ...mocks.data,
      owner: "user",
      has_unsaved_changes: true,
    };
    mocks.versions = {
      versions: [
        {
          id: "v2",
          version_number: 2,
          is_default: true,
          model: "turing_large",
          criteria: "Saved V2: check {{input}}",
          config_snapshot: { model: "turing_large", output: "Pass/Fail" },
        },
        {
          id: "v1",
          version_number: 1,
          is_default: false,
          model: "turing_large",
          criteria: "Saved V1: check {{input}}",
          config_snapshot: { model: "turing_large", output: "Pass/Fail" },
        },
      ],
    };
    window.history.replaceState({}, "", "/?v=1");
    render(<EvalDetailPage />);
    expect(mocks.lastPlaygroundProps?.unsavedDefinition).toBeNull();
  });
});
