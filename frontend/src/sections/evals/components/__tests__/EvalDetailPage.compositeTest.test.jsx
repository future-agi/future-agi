import React, { forwardRef, useEffect, useImperativeHandle } from "react";
import PropTypes from "prop-types";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  composite: null,
  update: vi.fn(),
  updateComposite: vi.fn(),
  create: vi.fn(),
  run: vi.fn(),
  notify: vi.fn(),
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
// The other EvalDetailPage suites stub the composite save out; this one
// watches it.
vi.mock("../../hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({ data: mocks.composite }),
  useUpdateCompositeEval: () => ({
    mutateAsync: mocks.updateComposite,
    isPending: false,
  }),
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
  // Ready at once; a run reports back, so Run Composite can be pressed again.
  const TestPlaygroundStub = forwardRef(function TestPlaygroundStub(
    { onReadyChange, onTestResult },
    ref,
  ) {
    useEffect(() => {
      onReadyChange(true);
    }, [onReadyChange]);
    useImperativeHandle(ref, () => ({
      runTest: (...args) => {
        mocks.run(...args);
        onTestResult?.(true, { output: "Passed" });
      },
    }));
    return null;
  });
  TestPlaygroundStub.propTypes = {
    onReadyChange: PropTypes.func,
    onTestResult: PropTypes.func,
  };
  return { default: TestPlaygroundStub };
});
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CodeEvalEditor", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => {
  // One edit of the form, through the control the page wires to markDirty.
  const CompositeDetailPanelStub = ({ name, onNameChange }) => (
    <button type="button" onClick={() => onNameChange(`${name} (edited)`)}>
      Edit the name
    </button>
  );
  CompositeDetailPanelStub.propTypes = {
    name: PropTypes.string,
    onNameChange: PropTypes.func,
  };
  return { default: CompositeDetailPanelStub };
});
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

// A composite whose default version pins its first child; the second has no
// pin. The detail and the default version's snapshot agree.
const CHILDREN = [
  {
    child_id: "child-1",
    child_name: "Tone",
    order: 0,
    weight: 1,
    config: { params: { strict: true } },
    pinned_version_id: "child-1-v3",
  },
  {
    child_id: "child-2",
    child_name: "Accuracy",
    order: 1,
    weight: 2,
    config: {},
    pinned_version_id: null,
  },
];
const PINS = { "child-1": "child-1-v3", "child-2": null };

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
  mocks.data = {
    id: "composite-1",
    name: "Support quality",
    owner: "user",
    template_type: "composite",
    eval_type: "llm",
    current_version: "V2",
    has_unsaved_changes: false,
    description: "",
    tags: [],
    config: {},
  };
  mocks.composite = {
    id: "composite-1",
    name: "Support quality",
    description: "",
    aggregation_enabled: true,
    aggregation_function: "weighted_avg",
    composite_child_axis: "",
    children: CHILDREN,
  };
  mocks.versions = {
    versions: [
      {
        id: "composite-1-v2",
        version_number: 2,
        is_default: true,
        criteria: "",
        config_snapshot: {
          aggregation_enabled: true,
          aggregation_function: "weighted_avg",
          composite_child_axis: "",
          children: CHILDREN,
        },
      },
    ],
  };
  mocks.updateComposite.mockResolvedValue({ version_number: 3 });
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
});

afterEach(() => vi.unstubAllGlobals());

const runComposite = () =>
  screen.getByRole("button", { name: "Run Composite" });

describe("EvalDetailPage: a composite's Test and Save", () => {
  it("runs a Test with no unsaved change without saving the composite", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);

    await waitFor(() => expect(runComposite()).toBeEnabled());
    await user.click(runComposite());

    expect(mocks.run).toHaveBeenCalledTimes(1);
    expect(mocks.updateComposite).not.toHaveBeenCalled();
  });

  it("saves an edited composite once before its Test, with every child's pin, and not again on the next Test", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(runComposite());

    await waitFor(() => expect(mocks.run).toHaveBeenCalledTimes(1));
    expect(mocks.updateComposite).toHaveBeenCalledTimes(1);
    expect(mocks.updateComposite).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "Support quality (edited)",
        child_template_ids: ["child-1", "child-2"],
        child_pinned_versions: PINS,
      }),
    );

    await waitFor(() => expect(runComposite()).toBeEnabled());
    await user.click(runComposite());
    await waitFor(() => expect(mocks.run).toHaveBeenCalledTimes(2));
    expect(mocks.updateComposite).toHaveBeenCalledTimes(1);
  });

  it("sends every child's pin when the composite is saved", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mocks.updateComposite).toHaveBeenCalledTimes(1));
    expect(mocks.updateComposite).toHaveBeenCalledWith(
      expect.objectContaining({ child_pinned_versions: PINS }),
    );
  });
});
