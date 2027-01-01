import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import EvalCreatePage from "../EvalCreatePage";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  notify: vi.fn(),
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  useParams: vi.fn(() => ({ draftId: "draft-1" })),
  useAuthContext: vi.fn(() => ({ role: "Owner" })),
  updateMutate: vi.fn(),
  updateMutateAsync: vi.fn(),
  publishNewMutateAsync: vi.fn(),
  axiosPut: vi.fn(),
  outputTypeConfig: vi.fn(),
  useFeatureLocked: vi.fn(() => ({ locked: false, isLoading: false })),
  useFeatureDenied: vi.fn(() => false),
  // A decision tree that can be saved: one check, two scores.
  tree: {
    schema: "fi-dag-v1",
    root: "n1",
    output_type: "score",
    nodes: [
      {
        id: "n1",
        kind: "check",
        check: { type: "contains", on: "output", value: "refund" },
        answers: [
          { label: "Pass", next: "leaf1" },
          { label: "Fail", next: "leaf2" },
        ],
      },
      { id: "leaf1", kind: "leaf", label: "Good", score: 1 },
      { id: "leaf2", kind: "leaf", label: "Bad", score: 0 },
    ],
  },
}));

vi.mock("react-router", async (importActual) => {
  const actual = await importActual();
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: mocks.useParams,
  };
});

vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
  // The decision tree's editor says a refusal itself.
  enqueueSnackbar: (...args) => mocks.notify(...args),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: mocks.useAuthContext,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
}));

// The page renders null until capabilities resolve, so the entitlement hooks are
// stubbed the same way the other hooks here are.
vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureLocked: (...args) => mocks.useFeatureLocked(...args),
  useFeatureDenied: (...args) => mocks.useFeatureDenied(...args),
}));
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));

vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => true,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.axiosGet(...args),
    post: mocks.axiosPost,
    put: mocks.axiosPut,
  },
  endpoints: {
    develop: {
      eval: {
        getEvalDetail: (id) => `/evals/${id}`,
        createEvalTemplateV2: "/evals/",
      },
      w7: { createDag: "/create-dag/" },
    },
  },
}));

// The tree's outline editor, reduced to one button that builds a whole tree.
vi.mock("../../types/DagDefinitionEditor", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ dag, onChange, asideTarget }) => (
    <div data-testid="dag-editor">
      {/* eslint-disable-next-line react/prop-types */}
      <p>{`${dag.nodes.length} nodes, aside ${asideTarget?.id ?? "missing"}`}</p>
      <button type="button" onClick={() => onChange(mocks.tree)}>
        Build tree
      </button>
    </div>
  ),
}));

vi.mock("../../hooks/useCreateEval", () => ({
  useCreateEval: () => ({ isLoading: false }),
}));

vi.mock("../../hooks/useEvalDetail", () => ({
  useUpdateEval: () => ({
    isLoading: false,
    mutate: mocks.updateMutate,
    mutateAsync: mocks.updateMutateAsync,
  }),
  usePublishEvalById: () => ({
    isLoading: false,
    mutateAsync: mocks.publishNewMutateAsync,
  }),
}));

vi.mock("../../hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ isLoading: false, mutateAsync: vi.fn() }),
}));

vi.mock("../../hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));

vi.mock("../../Helpers/compositeRuntimeConfig", () => ({
  buildCompositeChildConfigs: () => [],
}));

vi.mock("src/sections/common/EvalPicker/evalPickerConfigUtils", () => ({
  buildDataInjection: () => ({}),
}));

vi.mock("src/utils/utils", () => ({
  extractVariables: () => [],
  extractVariablesFromMessages: () => [],
}));

vi.mock("../ModelSelector", () => ({
  FAGI_MODEL_VALUES: new Set(["turing_large", "turing_flash"]),
}));

vi.mock("../InstructionEditor", () => ({ default: () => null }));
vi.mock("../LLMPromptEditor", () => ({ default: () => null }));
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../OutputTypeConfig", () => ({
  default: (props) => {
    mocks.outputTypeConfig(props);
    return null;
  },
}));
vi.mock("../CodeEvalEditor", () => ({
  default: () => null,
  PYTHON_CODE_TEMPLATE: "def evaluate():\n    return 1",
}));
vi.mock("../CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../TestPlayground", async () => {
  const ReactModule = await import("react");
  const TestPlaygroundMock = ReactModule.forwardRef(
    function TestPlaygroundMock() {
      return null;
    },
  );
  return { default: TestPlaygroundMock };
});
vi.mock("src/sections/projects/MonitorsView/UnsavedChangesDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  ),
}));

describe("EvalCreatePage permissions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
    mocks.useFeatureDenied.mockReturnValue(false);
    mocks.axiosPost.mockResolvedValue({ data: {} });
    mocks.axiosGet.mockResolvedValue({ data: {} });
  });

  it.each(["Viewer", "workspace_viewer"])(
    "shows a permission message without creating a draft for %s",
    (role) => {
      mocks.useParams.mockReturnValue({});
      mocks.useAuthContext.mockReturnValue({ role });
      render(<EvalCreatePage />);

      expect(
        screen.getByText(
          "You don't have permission to create or edit evaluations.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Save Evaluation" }),
      ).not.toBeInTheDocument();
      expect(mocks.axiosPost).not.toHaveBeenCalled();
    },
  );

  it("does not open an existing draft for a viewer", () => {
    mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
    mocks.useParams.mockReturnValue({ draftId: "draft-1" });
    mocks.useAuthContext.mockReturnValue({ role: "Viewer" });
    render(<EvalCreatePage />);

    expect(
      screen.getByText(
        "You don't have permission to create or edit evaluations.",
      ),
    ).toBeInTheDocument();
    expect(mocks.axiosGet).not.toHaveBeenCalled();
  });

  it("shows neither the form nor the permission message while the session loads", () => {
    mocks.useParams.mockReturnValue({});
    mocks.useAuthContext.mockReturnValue({ role: undefined, loading: true });
    render(<EvalCreatePage />);

    expect(
      screen.queryByText(
        "You don't have permission to create or edit evaluations.",
      ),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save Evaluation" }),
    ).not.toBeInTheDocument();
    expect(mocks.axiosPost).not.toHaveBeenCalled();
    expect(mocks.axiosGet).not.toHaveBeenCalled();
  });

  it("takes a viewer back to the evaluations list", async () => {
    const user = userEvent.setup();
    mocks.useParams.mockReturnValue({});
    mocks.useAuthContext.mockReturnValue({ role: "Viewer" });
    render(<EvalCreatePage />);

    await user.click(
      screen.getByRole("button", { name: "Back to evaluations" }),
    );
    expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/evaluations");
  });

  it("does not eagerly POST an empty draft on mount for a role that can edit evaluations", async () => {
    vi.useFakeTimers();
    try {
      mocks.useParams.mockReturnValue({});
      mocks.useAuthContext.mockReturnValue({ role: "Member" });
      mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
      render(<EvalCreatePage />);

      await vi.advanceTimersByTimeAsync(1500);
      expect(mocks.axiosPost).not.toHaveBeenCalled();
      expect(
        screen.queryByText(
          "You don't have permission to create or edit evaluations.",
        ),
      ).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not POST an empty draft past 800ms when agentic evals are locked and TURING_MODELS is denied", async () => {
    vi.useFakeTimers();
    try {
      mocks.useParams.mockReturnValue({});
      mocks.useAuthContext.mockReturnValue({ role: "Owner" });
      // Both AGENTIC_EVAL and TURING_MODELS locked (self-hosted/OSS org)
      mocks.useFeatureLocked.mockReturnValue({ locked: true, isLoading: false });
      render(<EvalCreatePage />);

      await vi.advanceTimersByTimeAsync(1500);
      expect(mocks.axiosPost).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Unit: EvalCreatePage name and custom tags", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useAuthContext.mockReturnValue({ role: "Owner" });
    mocks.useParams.mockReturnValue({ draftId: "draft-1" });
    mocks.updateMutateAsync.mockReset().mockResolvedValue({});
    mocks.axiosGet.mockResolvedValue({
      data: {
        result: {
          id: "draft-1",
          eval_type: "agent",
          tags: [],
          config: {},
        },
      },
    });
  });

  async function enterCodeEval(value) {
    render(<EvalCreatePage />);
    const input = screen.getByPlaceholderText("Eg: Hallucination detector");
    await userEvent.setup().click(screen.getByRole("tab", { name: "Code" }));
    fireEvent.change(input, { target: { value } });
    return {
      input,
      save: screen.getByRole("button", { name: "Save Evaluation" }),
    };
  }

  it.each([
    [" !", "Name is required."],
    ["-bad", "Start and end the name with a letter or number."],
    ["bad_", "Start and end the name with a letter or number."],
    ["a_-b", "Separate _ and - with a letter or number."],
    ["a-_b", "Separate _ and - with a letter or number."],
    ["x".repeat(256), "Use at most 255 characters."],
  ])(
    "explains invalid name case %# and allows correction",
    async (value, message) => {
      const { input, save } = await enterCodeEval(value);
      expect(input).toHaveAccessibleDescription(message);
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(save).toBeDisabled();
      expect(mocks.updateMutateAsync).not.toHaveBeenCalled();
      fireEvent.change(input, { target: { value: "A--B__2 !" } });
      expect(input).toHaveValue("a--b__2");
      expect(input).toHaveAttribute("aria-invalid", "false");
      expect(save).toBeEnabled();
    },
  );

  it.each(["1", "a".repeat(255)])(
    "publishes legal boundary case %#",
    async (name) => {
      const { save } = await enterCodeEval(name);
      await userEvent.setup().click(save);
      expect(mocks.updateMutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ name, publish: true }),
      );
    },
  );

  const duplicate = "An evaluation with this name already exists.";
  it.each([
    { statusCode: 400, result: duplicate },
    { statusCode: 400, details: { name: [duplicate] } },
    { response: { status: 422, data: { name: [duplicate] } } },
  ])(
    "shows a name refusal inline and retries after editing (%#)",
    async (error) => {
      mocks.updateMutateAsync.mockRejectedValueOnce(error);
      const { input, save } = await enterCodeEval("taken");
      const user = userEvent.setup();
      await user.click(save);
      await waitFor(() => expect(input).toHaveAccessibleDescription(duplicate));
      expect(input).toHaveFocus();
      expect(mocks.notify).not.toHaveBeenCalled();
      await user.type(input, "2");
      expect(input).toHaveAccessibleDescription("Enter unique evaluation name");
      await user.click(save);
      expect(mocks.updateMutateAsync).toHaveBeenLastCalledWith(
        expect.objectContaining({ name: "taken2", publish: true }),
      );
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/dashboard/evaluations/draft-1",
      );
    },
  );

  it.each([
    [{ transportCode: "ERR_NETWORK" }, "Failed to save evaluation"],
    [{ statusCode: 403, result: duplicate }, "Failed to save evaluation"],
    [{ statusCode: 500, name: [duplicate] }, "Failed to save evaluation"],
    [{ statusCode: 400, result: "Tag already exists." }, "Tag already exists."],
    [
      { statusCode: 400, name: "AxiosError", result: "Select a model." },
      "Select a model.",
    ],
    [
      {
        statusCode: 400,
        attr: "description",
        result: "Ensure this field has no more than 255 characters.",
      },
      "Ensure this field has no more than 255 characters.",
    ],
  ])(
    "keeps unrelated save failure %# out of the name field",
    async (error, message) => {
      mocks.updateMutateAsync.mockRejectedValueOnce(error);
      const { input, save } = await enterCodeEval("valid");
      await userEvent.setup().click(save);
      expect(mocks.notify).toHaveBeenCalledWith(message, { variant: "error" });
      expect(input).toHaveAccessibleDescription("Enter unique evaluation name");
    },
  );

  it("ignores a late refusal for a name that has changed", async () => {
    let rejectSave;
    mocks.updateMutateAsync.mockReturnValueOnce(
      new Promise((_, reject) => {
        rejectSave = reject;
      }),
    );
    const { input, save } = await enterCodeEval("taken");
    await userEvent.setup().click(save);
    expect(mocks.updateMutateAsync).toHaveBeenCalledTimes(1);
    fireEvent.change(input, { target: { value: "available" } });
    await act(async () => rejectSave({ statusCode: 400, result: duplicate }));
    expect(input).toHaveAccessibleDescription("Enter unique evaluation name");
    expect(save).toBeEnabled();
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it("uses safe guidance for an unknown name field error", async () => {
    mocks.updateMutateAsync.mockRejectedValueOnce({
      statusCode: 400,
      details: { name: ["IntegrityError: private constraint"] },
    });
    const { input, save } = await enterCodeEval("valid");
    await userEvent.setup().click(save);
    expect(input).toHaveAccessibleDescription(
      "Choose a different evaluation name.",
    );
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it("adds a trimmed custom tag when Enter is pressed", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    const input = screen.getByRole("textbox", { name: "Add custom tag" });

    await user.type(input, "  client-demo{Enter}");

    expect(screen.getByText("client-demo")).toBeInTheDocument();
    expect(input).toHaveValue("");
  });

  it("does not add a custom tag that is already selected", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    const input = screen.getByPlaceholderText("Add custom tag...");

    await user.type(input, "client-demo{Enter}");
    await user.type(input, "client-demo{Enter}");

    expect(screen.getAllByText("client-demo")).toHaveLength(1);
  });

  it("ignores whitespace-only custom tags", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    await user.type(
      screen.getByPlaceholderText("Add custom tag..."),
      "   {Enter}",
    );

    // Custom chips are the only ones drawn with the generic tag icon.
    expect(
      document.querySelectorAll('[data-icon="solar:tag-linear"]'),
    ).toHaveLength(0);
  });

  it.each([{}, { eval_tags: ["legacy-tag"] }])(
    "loads and edits a draft without a tags field: %j",
    async (fields) => {
      const user = userEvent.setup();
      mocks.axiosGet.mockResolvedValueOnce({
        data: { result: { id: "draft-1", eval_type: "agent", ...fields } },
      });
      render(<EvalCreatePage />);

      if (fields.eval_tags) {
        expect(await screen.findByText("legacy-tag")).toBeInTheDocument();
      }
      await user.type(
        screen.getByRole("textbox", { name: "Add custom tag" }),
        "new-tag{Enter}",
      );
      expect(await screen.findByText("new-tag")).toBeInTheDocument();
    },
  );

  it("shows custom tags loaded from an existing evaluation", async () => {
    mocks.axiosGet.mockResolvedValueOnce({
      data: {
        result: {
          id: "draft-1",
          eval_type: "agent",
          tags: ["client-demo"],
          config: {},
        },
      },
    });
    render(<EvalCreatePage />);

    expect(await screen.findByText("client-demo")).toBeInTheDocument();
  });

  it("keeps draft preset and custom tags when publishing and removes a custom tag", async () => {
    const user = userEvent.setup();
    mocks.axiosGet.mockResolvedValueOnce({
      data: {
        result: {
          id: "draft-1",
          eval_type: "code",
          tags: ["output_validation", "client-demo", "remove-me"],
          config: {},
        },
      },
    });
    render(<EvalCreatePage />);
    const chip = await screen.findByRole("button", { name: "remove-me" });
    chip.focus();
    await user.keyboard("{Backspace}");
    expect(screen.queryByText("remove-me")).not.toBeInTheDocument();
    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "tagroundtrip",
    );
    await user.type(
      screen.getByRole("textbox", { name: "Add custom tag" }),
      "  client-demo  ",
    );
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));
    await waitFor(() =>
      expect(mocks.updateMutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({
          tags: ["output_validation", "client-demo"],
          publish: true,
        }),
      ),
    );
  });

  it("retains pending text after a failed save and retries without duplication", async () => {
    const user = userEvent.setup();
    mocks.updateMutateAsync
      .mockRejectedValueOnce(new Error("Save failed"))
      .mockResolvedValueOnce({});
    render(<EvalCreatePage />);
    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "retrytags",
    );
    await user.click(screen.getByRole("tab", { name: "Code" }));
    const input = screen.getByRole("textbox", { name: "Add custom tag" });
    await user.type(input, "  retry-tag  ");
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));
    await waitFor(() =>
      expect(mocks.updateMutateAsync).toHaveBeenCalledTimes(1),
    );
    expect(input).toHaveValue("  retry-tag  ");
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));
    await waitFor(() => expect(input).toHaveValue(""));
    expect(mocks.updateMutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({ tags: ["retry-tag"] }),
    );
  });

  it("does not add a tag when Enter confirms IME composition", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    const input = screen.getByRole("textbox", { name: "Add custom tag" });
    await user.type(input, "client");

    fireEvent.keyDown(input, {
      key: "Enter",
      nativeEvent: { isComposing: true },
      isComposing: true,
    });

    expect(screen.queryByText("client")).not.toBeInTheDocument();
    expect(input).toHaveValue("client");
  });

  it("includes pending custom tag input when saving the evaluation", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "Client evaluation",
    );
    await user.click(screen.getByRole("tab", { name: "Code" }));
    await user.type(
      screen.getByRole("textbox", { name: "Add custom tag" }),
      "pending-tag",
    );
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));

    await waitFor(() => {
      expect(mocks.updateMutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ tags: ["pending-tag"], publish: true }),
      );
    });
  });

  it("includes custom tags when saving the evaluation", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "Client evaluation",
    );
    await user.click(screen.getByRole("tab", { name: "Code" }));
    await user.type(
      screen.getByPlaceholderText("Add custom tag..."),
      "client-demo{Enter}",
    );
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));

    await waitFor(() => {
      expect(mocks.updateMutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({ tags: ["client-demo"], publish: true }),
      );
    });
  });
});

describe("Unit: EvalCreatePage save before the draft exists", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useAuthContext.mockReturnValue({ role: "Owner" });
    mocks.useParams.mockReturnValue({});
    mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
    mocks.axiosGet.mockResolvedValue({ data: {} });
    mocks.axiosPost.mockResolvedValue({ data: { result: { id: "new-1" } } });
    mocks.publishNewMutateAsync.mockReset().mockResolvedValue({});
  });

  it("shows the publish refusal when Save creates the draft", async () => {
    const user = userEvent.setup();
    const message = "An evaluation with this name already exists.";
    mocks.publishNewMutateAsync.mockRejectedValueOnce({
      statusCode: 400,
      result: message,
    });
    render(<EvalCreatePage />);
    const input = screen.getByPlaceholderText("Eg: Hallucination detector");
    await user.click(screen.getByRole("tab", { name: "Code" }));
    fireEvent.change(input, { target: { value: "taken" } });
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));
    await waitFor(() => expect(input).toHaveAccessibleDescription(message));
    expect(mocks.publishNewMutateAsync).toHaveBeenCalledTimes(1);
    expect(mocks.navigate).not.toHaveBeenCalledWith(
      "/dashboard/evaluations/new-1",
    );
  });

  it("publishes a code eval saved before the 800 ms draft autosave through the eval update hook", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "quicksave",
    );
    await user.click(screen.getByRole("tab", { name: "Code" }));
    await user.click(screen.getByRole("button", { name: "Save Evaluation" }));

    await waitFor(() =>
      expect(mocks.publishNewMutateAsync).toHaveBeenCalledWith({
        templateId: "new-1",
        payload: expect.objectContaining({
          name: "quicksave",
          eval_type: "code",
          publish: true,
        }),
      }),
    );
    // The save created the draft itself; no autosave ran first.
    expect(mocks.axiosPost).toHaveBeenCalledTimes(1);
    expect(mocks.updateMutateAsync).not.toHaveBeenCalled();
    // No raw PUT bypasses the hook's payload clean-up and cache invalidation.
    expect(mocks.axiosPut).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/dashboard/evaluations/new-1",
      ),
    );
  });
});


describe("Unit: EvalCreatePage decision tree", () => {
  const openTree = async (user) => {
    render(<EvalCreatePage />);
    await user.click(screen.getByRole("tab", { name: "Decision tree" }));
  };
  const saveButton = () =>
    screen.getByRole("button", { name: "Save decision tree" });

  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useAuthContext.mockReturnValue({ role: "Owner" });
    mocks.useParams.mockReturnValue({});
    mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
    mocks.useFeatureDenied.mockReturnValue(false);
    mocks.axiosGet.mockResolvedValue({ data: {} });
    mocks.axiosPost.mockResolvedValue({ data: { result: { id: "tree-1" } } });
  });

  afterEach(() => setLaunchOverrideForTest(null));

  it("offers a Decision tree tab, and no tab for a type that is not released", async () => {
    // What a deployed build shows (a unit test shows every surface).
    setLaunchOverrideForTest({ launch: true });
    await openTree(userEvent.setup());
    expect(screen.queryByRole("tab", { name: "Remote scorer" })).toBeNull();
    // Its graph and test have a place, and the fields its route takes none of
    // are gone.
    expect(
      screen.getByText("1 nodes, aside typed-eval-aside"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("textbox", { name: "Add custom tag" }),
    ).toBeNull();
    expect(screen.queryByText("Error Localization")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Test Evaluation" }),
    ).toBeNull();
  });

  it("saves the tree through its own route and never as a draft", async () => {
    const user = userEvent.setup();
    await openTree(user);
    fireEvent.change(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      { target: { value: "refund-tree" } },
    );
    expect(saveButton()).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Build tree" }));
    // Past the 800 ms draft autosave of the other types.
    await act(() => new Promise((resolve) => setTimeout(resolve, 1000)));
    expect(mocks.axiosPost).not.toHaveBeenCalled();
    expect(mocks.updateMutate).not.toHaveBeenCalled();

    await user.click(saveButton());
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith(
        "/dashboard/evaluations/tree-1",
      ),
    );
    expect(mocks.axiosPost.mock.calls).toEqual([
      [
        "/create-dag/",
        { name: "refund-tree", output_type: "score", dag: mocks.tree },
      ],
    ]);
  });

  it("says why the server refused the tree and stays on the page", async () => {
    const user = userEvent.setup();
    const message = "An evaluation with this name already exists.";
    mocks.axiosPost.mockRejectedValueOnce({ errors: [message] });
    await openTree(user);
    fireEvent.change(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      { target: { value: "taken" } },
    );
    await user.click(screen.getByRole("button", { name: "Build tree" }));
    await user.click(saveButton());
    await waitFor(() =>
      expect(mocks.notify).toHaveBeenCalledWith(message, { variant: "error" }),
    );
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(saveButton()).toBeEnabled();
  });

  it("keeps the tree on a look at another tab, and Composite its own buttons", async () => {
    const user = userEvent.setup();
    await openTree(user);
    await user.click(screen.getByRole("button", { name: "Build tree" }));

    await user.click(screen.getByRole("tab", { name: "Code" }));
    expect(screen.queryByTestId("dag-editor")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Save Evaluation" }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Decision tree" }));
    expect(
      screen.getByText("3 nodes, aside typed-eval-aside"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Save Evaluation" }),
    ).toBeNull();

    await user.click(screen.getByRole("tab", { name: "Composite" }));
    expect(screen.queryByTestId("dag-editor")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Save Evaluation" }),
    ).toBeInTheDocument();
  });
});

describe("Unit: EvalCreatePage lazy draft when Turing models are denied", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useAuthContext.mockReturnValue({ role: "Owner" });
    mocks.useParams.mockReturnValue({});
    mocks.useFeatureLocked.mockImplementation((feature) => ({
      locked: feature === "turing_models",
      isLoading: false,
    }));
    mocks.useFeatureDenied.mockImplementation((feature) => feature === "turing_models");
    mocks.axiosGet.mockResolvedValue({ data: {} });
    mocks.axiosPost.mockResolvedValue({ data: { result: { id: "draft-byok" } } });
  });

  it("omits blank model when creating the lazy draft after first edit", async () => {
    const user = userEvent.setup();
    render(<EvalCreatePage />);

    await user.type(
      screen.getByPlaceholderText("Eg: Hallucination detector"),
      "BYOK eval",
    );

    await waitFor(
      () => {
        expect(mocks.axiosPost).toHaveBeenCalledWith(
          "/evals/",
          expect.not.objectContaining({ model: "" }),
        );
      },
      { timeout: 3000 },
    );
    expect(mocks.axiosPost.mock.calls[0][1]).toMatchObject({
      is_draft: true,
    });
  });
});

describe("Unit: EvalCreatePage autosave while Choices is incomplete", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.useAuthContext.mockReturnValue({ role: "Owner" });
    mocks.useFeatureLocked.mockReturnValue({ locked: false, isLoading: false });
    mocks.useFeatureDenied.mockReturnValue(false);
    mocks.axiosPost.mockResolvedValue({ data: { result: { id: "new-1" } } });
    mocks.axiosGet.mockResolvedValue({
      data: {
        result: {
          id: "draft-1",
          name: "tone",
          eval_type: "llm",
          model: "gpt-4o",
          output_type_normalized: "pass_fail",
          config: {},
        },
      },
    });
  });

  const field = () => mocks.outputTypeConfig.mock.calls.at(-1)[0];
  const choose = (scores) =>
    act(async () => {
      field().onOutputTypeChange("deterministic");
      field().onChoiceScoresChange(scores);
    });
  const autosave = () => act(() => new Promise((r) => setTimeout(r, 1000)));

  it("holds the output type back until there are two choices, then saves it", async () => {
    mocks.useParams.mockReturnValue({ draftId: "draft-1" });
    render(<EvalCreatePage />);
    await waitFor(() => expect(mocks.outputTypeConfig).toHaveBeenCalled());
    await autosave();
    mocks.updateMutate.mockClear();

    await choose({ "Choice 1": 0.5 });
    await autosave();
    for (const [payload] of mocks.updateMutate.mock.calls) {
      expect(payload).not.toHaveProperty("output_type");
      expect(payload).not.toHaveProperty("choice_scores");
      expect(payload).toHaveProperty("pass_threshold");
    }

    await choose({ "Choice 1": 0.5, "Choice 2": 1 });
    await autosave();
    expect(mocks.updateMutate.mock.calls.at(-1)[0]).toMatchObject({
      output_type: "deterministic",
      choice_scores: { "Choice 1": 0.5, "Choice 2": 1 },
    });
  });

  it("creates the draft without the incomplete choices", async () => {
    mocks.useParams.mockReturnValue({});
    render(<EvalCreatePage />);
    fireEvent.change(
      await screen.findByPlaceholderText("Eg: Hallucination detector"),
      { target: { value: "tone" } },
    );
    await choose({ "Choice 1": 0.5 });
    await autosave();
    expect(mocks.axiosPost).toHaveBeenCalledTimes(1);
    expect(mocks.axiosPost.mock.calls[0][1]).toMatchObject({ is_draft: true });
    expect(mocks.axiosPost.mock.calls[0][1]).not.toHaveProperty("output_type");
  });
});
