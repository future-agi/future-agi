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
  playground: {},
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
// A composite renders neither editor.
vi.mock("../LLMPromptEditor", () => ({ default: () => null }));
vi.mock("../InstructionEditor", () => ({ default: () => null }));
vi.mock("../TestPlayground", () => {
  // Ready at once; a run reports back, so Run Composite can be pressed again.
  // It can open an older version, as its version list does.
  const TestPlaygroundStub = forwardRef(
    function TestPlaygroundStub(props, ref) {
      const { onReadyChange, onTestResult, onVersionSelect } = props;
      mocks.playground = props;
      useEffect(() => {
        onReadyChange(true);
      }, [onReadyChange]);
      useImperativeHandle(ref, () => ({
        runTest: (...args) => {
          mocks.run(...args);
          onTestResult?.(true, { output: "Passed" });
        },
      }));
      return (
        <button type="button" onClick={() => onVersionSelect?.(OLDER_VERSION)}>
          View V1
        </button>
      );
    },
  );
  TestPlaygroundStub.propTypes = {
    onReadyChange: PropTypes.func,
    onTestResult: PropTypes.func,
    onVersionSelect: PropTypes.func,
  };
  return { default: TestPlaygroundStub };
});
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CodeEvalEditor", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => {
  // One edit of the form, through the control the page wires to markDirty.
  // And one removal of a child, through the panel's own list.
  const CompositeDetailPanelStub = ({
    name,
    onNameChange,
    children,
    onChildrenChange,
  }) => (
    <>
      <button type="button" onClick={() => onNameChange(`${name} (edited)`)}>
        Edit the name
      </button>
      <button
        type="button"
        onClick={() => onChildrenChange(children.slice(0, 1))}
      >
        Remove the second child
      </button>
    </>
  );
  CompositeDetailPanelStub.propTypes = {
    name: PropTypes.string,
    onNameChange: PropTypes.func,
    children: PropTypes.array,
    onChildrenChange: PropTypes.func,
  };
  return { default: CompositeDetailPanelStub };
});
vi.mock("../EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../EvalUsageTab", () => ({ default: () => null }));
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

// V1, older: it pinned the first child to another version, with other
// settings, and pinned the second child too.
const OLDER_VERSION = vi.hoisted(() => ({
  id: "composite-1-v1",
  version_number: 1,
  is_default: false,
  criteria: "",
  config_snapshot: {
    aggregation_enabled: true,
    aggregation_function: "weighted_avg",
    composite_child_axis: "",
    children: [
      {
        child_id: "child-1",
        child_name: "Tone",
        order: 0,
        weight: 1,
        config: { params: { strict: false } },
        pinned_version_id: "child-1-v1",
      },
      {
        child_id: "child-2",
        child_name: "Accuracy",
        order: 1,
        weight: 2,
        config: {},
        pinned_version_id: "child-2-v7",
      },
    ],
  },
}));

// The save made V3, which took the default mark from V2.
const versionsAfterSave = () => ({
  versions: [
    {
      ...mocks.versions.versions[0],
      id: "composite-1-v3",
      version_number: 3,
    },
    { ...mocks.versions.versions[0], is_default: false },
  ],
});

beforeEach(() => {
  vi.clearAllMocks();
  mocks.playground = {};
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

  it("keeps Run Composite enabled after an edited Test, once the save has moved the default mark", async () => {
    mocks.updateComposite.mockImplementation(async () => {
      mocks.versions = versionsAfterSave();
      return { version_number: 3 };
    });
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(runComposite());
    await waitFor(() => expect(mocks.run).toHaveBeenCalledTimes(1));

    await waitFor(() => expect(runComposite()).toBeEnabled());
    await user.click(runComposite());
    await waitFor(() => expect(mocks.run).toHaveBeenCalledTimes(2));
  });

  it("keeps Run Composite enabled after a Save, once the save has moved the default mark", async () => {
    mocks.updateComposite.mockImplementation(async () => {
      mocks.versions = versionsAfterSave();
      return { version_number: 3 };
    });
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(mocks.updateComposite).toHaveBeenCalledTimes(1));

    await waitFor(() => expect(runComposite()).toBeEnabled());
  });

  it("saves an older version loaded into the form with that version's pins and settings", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "View V1" }));
    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mocks.updateComposite).toHaveBeenCalledTimes(1));
    expect(mocks.updateComposite).toHaveBeenCalledWith(
      expect.objectContaining({
        child_template_ids: ["child-1", "child-2"],
        child_configs: { "child-1": { params: { strict: false } } },
        child_pinned_versions: {
          "child-1": "child-1-v1",
          "child-2": "child-2-v7",
        },
      }),
    );
  });

  it("keeps the remaining child's pin when a child is removed", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(
      screen.getByRole("button", { name: "Remove the second child" }),
    );
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mocks.updateComposite).toHaveBeenCalledTimes(1));
    expect(mocks.updateComposite).toHaveBeenCalledWith(
      expect.objectContaining({
        child_template_ids: ["child-1"],
        child_pinned_versions: { "child-1": "child-1-v3" },
      }),
    );
  });

  it("tells the version list when the form has unsaved changes", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());
    expect(mocks.playground.unsavedChanges).toBe(false);

    await user.click(screen.getByRole("button", { name: "Edit the name" }));

    await waitFor(() => expect(mocks.playground.unsavedChanges).toBe(true));
  });
});
