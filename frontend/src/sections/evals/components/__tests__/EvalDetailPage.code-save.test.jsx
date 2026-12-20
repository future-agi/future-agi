/* eslint-disable react/prop-types */
import React, { forwardRef, useEffect, useImperativeHandle } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

// The walk of code evals saved a code eval and found the page body blank with
// only the toast. After Save Version the page keeps showing the saved eval:
// its name, its code in the editor, and the new version in the URL.
const SAVED_CODE = "def evaluate(output):\n    return output == 'yes'\n";
const EDIT = "# strict";

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  update: vi.fn(),
  create: vi.fn(),
  notify: vi.fn(),
  switchToVersion: vi.fn(),
}));
vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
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
  useEvalDetail: () => ({ data: mocks.data, isLoading: false }),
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
vi.mock("../../hooks/useGroundTruth", async (importOriginal) => ({
  ...(await importOriginal()),
  useGroundTruthList: () => ({ data: undefined }),
}));
vi.mock("src/utils/axios", () => ({ default: {}, endpoints: {} }));
vi.mock("src/components/custom-model-dropdown/KeysDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/resizablePanels/ResizablePanels", () => ({
  default: ({ leftPanel, rightPanel }) => (
    <>
      {leftPanel}
      {rightPanel}
    </>
  ),
}));
vi.mock("../LLMPromptEditor", () => ({ default: () => null }));
vi.mock("../InstructionEditor", () => ({ default: () => null }));
vi.mock("../CodeEvalEditor", () => ({
  default: ({ code, setCode }) => (
    <textarea
      aria-label="Code"
      value={code}
      onChange={(e) => setCode(e.target.value)}
    />
  ),
}));
vi.mock("../TestPlayground", () => ({
  default: forwardRef(function Playground({ onReadyChange }, ref) {
    useEffect(() => {
      onReadyChange(true);
    }, [onReadyChange]);
    useImperativeHandle(ref, () => ({
      runTest: vi.fn(),
      switchToVersion: mocks.switchToVersion,
    }));
    return null;
  }),
}));
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../EvalUsageTab", () => ({ default: () => null }));
vi.mock("../VersionBadge", () => ({ default: () => null }));
vi.mock("../BulkDeleteDialog", () => ({ default: () => null }));

const CONFIG = {
  code: SAVED_CODE,
  language: "python",
  output: "Pass/Fail",
  eval_type_id: "CustomCodeEval",
  required_keys: ["output"],
};

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
  // A custom code eval as Save Evaluation leaves it: publishing created V1
  // from the template config, which holds the code.
  mocks.data = {
    id: "answers-yes",
    name: "answers_yes",
    owner: "user",
    eval_type: "code",
    code: SAVED_CODE,
    output_type: "pass_fail",
    pass_threshold: 0.5,
    description: "",
    tags: [],
    config: CONFIG,
  };
  mocks.versions = {
    versions: [
      {
        id: "v1",
        version_number: 1,
        is_default: true,
        criteria: SAVED_CODE,
        config_snapshot: CONFIG,
      },
    ],
  };
  mocks.update.mockResolvedValue({});
  mocks.create.mockResolvedValue({ id: "v2", version_number: 2 });
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

const codeBox = () => screen.getByLabelText("Code");

describe("Code eval stays on screen after Save", () => {
  it("opens the saved code eval with its code", async () => {
    render(<EvalDetailPage />);
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get("v")).toBe("1"),
    );
    expect(screen.getAllByText("answers_yes").length).toBeGreaterThan(0);
    expect(codeBox()).toHaveValue(SAVED_CODE);
  });

  it("keeps the saved eval and its code on screen after Save Version", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(codeBox()).toHaveValue(SAVED_CODE));
    // Initial population deliberately suppresses dirty events briefly.
    await new Promise((resolve) => setTimeout(resolve, 120));
    await userEvent.type(codeBox(), EDIT);
    await userEvent.click(screen.getByRole("button", { name: "Save Version" }));

    await waitFor(() => expect(mocks.create).toHaveBeenCalled());
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get("v")).toBe("2"),
    );
    expect(mocks.notify).toHaveBeenCalledWith(
      "Version V2 saved",
      expect.objectContaining({ variant: "success" }),
    );
    // The body is still there: the eval's name and the code just saved.
    expect(screen.getAllByText("answers_yes").length).toBeGreaterThan(0);
    expect(codeBox()).toHaveValue(`${SAVED_CODE}${EDIT}`);
    expect(
      screen.getByRole("button", { name: "Save Version" }),
    ).toBeInTheDocument();
  });
});

describe("Test Evaluation hint on a code eval", () => {
  const testButtonWrapper = () =>
    screen.getByRole("button", { name: "Test Evaluation" }).parentElement;

  it("never says instructions are required", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(codeBox()).toHaveValue(SAVED_CODE));
    await userEvent.hover(testButtonWrapper());
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(
      screen.queryByText("Instructions are required"),
    ).not.toBeInTheDocument();
  });

  it("says code is required when the code is empty", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(codeBox()).toHaveValue(SAVED_CODE));
    await new Promise((resolve) => setTimeout(resolve, 120));
    await userEvent.clear(codeBox());
    await userEvent.hover(testButtonWrapper());
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Code is required",
    );
    expect(
      screen.queryByText("Instructions are required"),
    ).not.toBeInTheDocument();
  });
});
