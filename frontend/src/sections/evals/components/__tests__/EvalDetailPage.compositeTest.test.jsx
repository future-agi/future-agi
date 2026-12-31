import React, { forwardRef, useEffect, useImperativeHandle } from "react";
import PropTypes from "prop-types";
import { beforeEach, afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  composite: null,
  childDetails: {},
  update: vi.fn(),
  updateComposite: vi.fn(),
  duplicate: vi.fn(),
  create: vi.fn(),
  run: vi.fn(),
  notify: vi.fn(),
  playground: {},
  playgroundMounts: 0,
  panel: {},
  evalId: "composite-1",
}));

vi.mock("react-router", async (original) => ({
  ...(await original()),
  useParams: () => ({ evalId: mocks.evalId }),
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
  useDuplicateEval: () => ({ mutate: mocks.duplicate }),
  evalDetailQuery: (id) => ({
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- test stub
    queryKey: ["evals", "detail", id],
    queryFn: async () => mocks.childDetails[id] ?? null,
  }),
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
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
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
        mocks.playgroundMounts += 1;
      }, []);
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
  const CompositeDetailPanelStub = (props) => {
    const { name, onNameChange, children, onChildrenChange } = props;
    mocks.panel = props;
    return (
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
  };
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
  mocks.playgroundMounts = 0;
  mocks.panel = {};
  mocks.evalId = "composite-1";
  mocks.childDetails = {};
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

// The composite save's 400 as src/utils/axios.js rejects it: the envelope of
// futureagi/tfc/utils/api_errors.py plus the status and transport code.
const SEAT_REFUSAL =
  "Jury seats still use an evaluation you removed: judge-a. Point each seat to another evaluation saved in this composite or remove it, save the jury, then save again.";
const seatRefusal = () => ({
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: SEAT_REFUSAL,
  message: SEAT_REFUSAL,
  error: SEAT_REFUSAL,
  result: SEAT_REFUSAL,
  statusCode: 400,
  transportCode: "ERR_BAD_REQUEST",
});

const runComposite = () =>
  screen.getByRole("button", { name: "Run Composite" });

const openMoreMenuButton = () =>
  screen.queryByRole("button", { name: "More actions" }) ??
  document
    .querySelector('[data-icon="solar:menu-dots-bold"]')
    .closest("button");

describe("EvalDetailPage: a composite's Test and Save", () => {
  it("offers the test panel a Code child's inputs beside its siblings'", async () => {
    mocks.composite = {
      ...mocks.composite,
      children: [
        { ...CHILDREN[0], eval_type: "llm", required_keys: ["output"] },
        { ...CHILDREN[1], eval_type: "code", required_keys: [] },
      ],
    };
    mocks.childDetails = {
      "child-1": {
        owner: "user",
        eval_type: "llm",
        required_keys: ["output"],
        config: {},
      },
      "child-2": {
        owner: "user",
        eval_type: "code",
        required_keys: [],
        config: {
          language: "python",
          code: "def evaluate(input, output, expected):\n    return True",
        },
      },
    };
    render(<EvalDetailPage />);

    await waitFor(() =>
      expect(mocks.playground.requiredKeys).toEqual([
        "output",
        "input",
        "expected",
      ]),
    );
  });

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

  it.each(["Save Changes", "Run Composite"])(
    "%s says why a removed child with a jury seat is refused, and keeps the edit",
    async (action) => {
      mocks.updateComposite.mockRejectedValue(seatRefusal());
      const user = userEvent.setup();
      render(<EvalDetailPage />);
      await waitFor(() => expect(runComposite()).toBeEnabled());

      await user.click(
        screen.getByRole("button", { name: "Remove the second child" }),
      );
      await user.click(screen.getByRole("button", { name: action }));

      await waitFor(() =>
        expect(mocks.notify).toHaveBeenCalledWith(SEAT_REFUSAL, {
          variant: "error",
        }),
      );
      expect(mocks.notify).toHaveBeenCalledTimes(1);
      expect(mocks.run).not.toHaveBeenCalled();
      expect(mocks.playground.unsavedChanges).toBe(true);
      expect(mocks.panel.children.map((c) => c.child_id)).toEqual(["child-1"]);
    },
  );

  it("keeps an unsaved edit when the composite is read again", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    // As after a Set as Default that answered while the edit was being made.
    mocks.composite = { ...mocks.composite, name: "Read again" };
    rerender(<EvalDetailPage />);
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(mocks.updateComposite).toHaveBeenCalledTimes(1));
    expect(mocks.updateComposite).toHaveBeenCalledWith(
      expect.objectContaining({ name: "Support quality (edited)" }),
    );
  });

  it("fills the form from the next composite, unsaved edit or not", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    // The page stays mounted when it moves to another composite (Duplicate).
    mocks.evalId = "composite-2";
    mocks.composite = {
      ...mocks.composite,
      id: "composite-2",
      name: "Another composite",
    };
    rerender(<EvalDetailPage />);

    await waitFor(() => expect(mocks.panel.name).toBe("Another composite"));
  });

  it("marks an edit made just after a Save's re-read as unsaved", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Edit the name" }));
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(mocks.playground.unsavedChanges).toBe(false));

    mocks.data = { ...mocks.data };
    rerender(<EvalDetailPage />);
    await new Promise((resolve) => setTimeout(resolve, 20));
    await user.click(screen.getByRole("button", { name: "Edit the name" }));

    expect(mocks.playground.unsavedChanges).toBe(true);
  });

  it("labels a loaded version's children from the live composite", async () => {
    mocks.composite = {
      ...mocks.composite,
      children: [
        { ...CHILDREN[0], eval_type: "code" },
        {
          ...CHILDREN[1],
          eval_type: "llm",
          pinned_version_id: "child-2-v7",
          pinned_version_number: 7,
        },
      ],
    };
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "View V1" }));

    await waitFor(() =>
      expect(mocks.panel.children[0].pinned_version_id).toBe("child-1-v1"),
    );
    expect(
      mocks.panel.children.map((c) => [c.eval_type, c.pinned_version_number]),
    ).toEqual([
      ["code", null],
      ["llm", 7],
    ]);
  });

  it("tells the version list when the form has unsaved changes", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());
    expect(mocks.playground.unsavedChanges).toBe(false);

    await user.click(screen.getByRole("button", { name: "Edit the name" }));

    await waitFor(() => expect(mocks.playground.unsavedChanges).toBe(true));
  });

  it("resets version badge, viewing banner, and test state when navigating to a duplicated composite", async () => {
    const user = userEvent.setup();
    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());
    expect(screen.getByText("V2")).toBeInTheDocument();
    expect(window.location.search).toBe("?v=2");

    // Run a test before duplicating so we also verify transient test state clears.
    await user.click(runComposite());
    await waitFor(() =>
      expect(screen.getByText("Test completed")).toBeInTheDocument(),
    );

    const cloneV1 = {
      id: "composite-2-v1",
      version_number: 1,
      is_default: true,
      criteria: "",
      config_snapshot: {
        aggregation_enabled: true,
        aggregation_function: "weighted_avg",
        composite_child_axis: "",
        children: CHILDREN,
      },
    };
    const triggerDuplicateTo = async (nextId, nextName, nextVersion) => {
      mocks.duplicate.mockImplementationOnce((_name, callbacks) => {
        mocks.evalId = nextId;
        mocks.data = {
          ...mocks.data,
          id: nextId,
          name: nextName,
          current_version: "V1",
        };
        mocks.composite = {
          ...mocks.composite,
          id: nextId,
          name: nextName,
        };
        mocks.versions = { versions: [nextVersion] };
        callbacks?.onSuccess?.({ eval_template_id: nextId });
      });
      await user.click(openMoreMenuButton());
      await user.click(screen.getByText("Duplicate"));
    };

    const mountsBeforeDuplicate = mocks.playgroundMounts;

    // Case 1: navigating from default V2 to a duplicated V1 clone via Duplicate onSuccess.
    await triggerDuplicateTo("composite-2", "Support quality copy", cloneV1);

    await waitFor(() => expect(screen.getByText("V1")).toBeInTheDocument());
    expect(screen.queryByText("V2")).not.toBeInTheDocument();
    await waitFor(() => expect(window.location.search).toBe("?v=1"));
    expect(screen.queryByText("Test completed")).not.toBeInTheDocument();
    expect(mocks.playgroundMounts).toBeGreaterThan(mountsBeforeDuplicate);

    // Case 2: viewing a non-default older version banner on composite-2, then duplicating to composite-3.
    await user.click(screen.getByRole("button", { name: "View V1" }));
    await waitFor(() =>
      expect(
        screen.getByText(/Edit and save to create a new version/i),
      ).toBeInTheDocument(),
    );

    const cloneV1Second = { ...cloneV1, id: "composite-3-v1" };
    await triggerDuplicateTo(
      "composite-3",
      "Support quality copy 2",
      cloneV1Second,
    );

    await waitFor(() =>
      expect(
        screen.queryByText(/Edit and save to create a new version/i),
      ).not.toBeInTheDocument(),
    );
    expect(screen.getByText("V1")).toBeInTheDocument();
    await waitFor(() => expect(window.location.search).toBe("?v=1"));
  });

  it("shows the backend refusal message when duplicating a composite fails", async () => {
    const user = userEvent.setup();
    mocks.duplicate.mockImplementation((_name, callbacks) => {
      callbacks?.onError?.({
        statusCode: 400,
        result: "Composite evaluator has no evaluators to duplicate.",
      });
    });

    render(<EvalDetailPage />);
    await waitFor(() => expect(runComposite()).toBeEnabled());

    await user.click(openMoreMenuButton());
    await user.click(screen.getByText("Duplicate"));

    expect(mocks.duplicate).toHaveBeenCalledTimes(1);
    expect(mocks.notify).toHaveBeenCalledWith(
      "Composite evaluator has no evaluators to duplicate.",
      { variant: "error" },
    );
  });
});
