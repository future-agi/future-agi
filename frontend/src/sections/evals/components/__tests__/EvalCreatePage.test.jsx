import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import EvalCreatePage from "../EvalCreatePage";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  useParams: vi.fn(() => ({ draftId: "draft-1" })),
  useAuthContext: vi.fn(() => ({ role: "Owner" })),
  updateMutate: vi.fn(),
  updateMutateAsync: vi.fn(),
  publishNewMutateAsync: vi.fn(),
  axiosPut: vi.fn(),
  useFeatureLocked: vi.fn(() => ({ locked: false, isLoading: false })),
  useFeatureDenied: vi.fn(() => false),
}));

vi.mock("react-router", async (importActual) => {
  const actual = await importActual();
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: mocks.useParams,
  };
});

vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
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
    },
  },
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
vi.mock("../OutputTypeConfig", () => ({ default: () => null }));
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

describe("Unit: EvalCreatePage custom tags", () => {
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
