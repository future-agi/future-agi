/* eslint-disable react/prop-types */
import React, { forwardRef, useImperativeHandle } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import EvalDetailPage from "../EvalDetailPage";

// Save Version keeps the test panel's Tracing/Dataset inputs with the version,
// loading a version seeds the panel from them, and a test whose result never
// arrives does not leave the page on "Running..." forever.
const SAVED_CODE = "def evaluate(output):\n    return output == 'yes'\n";
const PROJECT = "00000000-0000-4000-8000-000000000001";
const V1_MAPPING = {
  tracing: {
    mapping: { output: "span.output" },
    project_id: PROJECT,
    row_type: "Span",
  },
};

const mocks = vi.hoisted(() => ({
  data: null,
  versions: { versions: [] },
  update: vi.fn(),
  create: vi.fn(),
  notify: vi.fn(),
  runTest: vi.fn(),
  getTestMapping: vi.fn(),
  playgroundProps: [],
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
vi.mock("../TestPlayground", async () => {
  const { useEffect } = await import("react");
  return {
    default: forwardRef(function Playground(props, ref) {
      mocks.playgroundProps.push(props);
      const { onReadyChange } = props;
      useEffect(() => {
        onReadyChange(true);
      }, [onReadyChange]);
      useImperativeHandle(ref, () => ({
        runTest: mocks.runTest,
        switchToVersion: vi.fn(),
        getTestMapping: mocks.getTestMapping,
      }));
      return null;
    }),
  };
});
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

const lastPlaygroundProps = () => mocks.playgroundProps.at(-1);
const seed = () => lastPlaygroundProps().testMappingSeed;
const codeBox = () => screen.getByLabelText("Code");
const testButton = () =>
  screen.getByRole("button", { name: /Test Evaluation|Running/ });

beforeEach(() => {
  vi.clearAllMocks();
  mocks.playgroundProps.length = 0;
  window.history.replaceState({}, "", "/");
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
        test_mapping: V1_MAPPING,
      },
    ],
  };
  mocks.update.mockResolvedValue({});
  mocks.getTestMapping.mockReturnValue(null);
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Test panel inputs are kept per version", () => {
  it("seeds the test panel from the loaded version's saved inputs", async () => {
    render(<EvalDetailPage />);
    await waitFor(() =>
      expect(seed()?.tracing).toEqual({
        mapping: { output: "span.output" },
        projectId: PROJECT,
        rowType: "Span",
      }),
    );
    expect(seed().dataset).toEqual({ mapping: {} });
  });

  it("sends the panel's mapping with Save Version and reopens on the saved one", async () => {
    const sent = {
      tracing: { mapping: { output: "trace.output" }, row_type: "Trace" },
    };
    const saved = { ...sent, dataset: { mapping: { output: "answer" } } };
    mocks.getTestMapping.mockReturnValue(sent);
    mocks.create.mockResolvedValue({
      id: "v2",
      version_number: 2,
      is_default: true,
      test_mapping: saved,
    });

    render(<EvalDetailPage />);
    await waitFor(() => expect(codeBox()).toHaveValue(SAVED_CODE));
    await waitFor(() => expect(seed()).toBeTruthy());
    await new Promise((resolve) => setTimeout(resolve, 120));
    fireEvent.change(codeBox(), { target: { value: `${SAVED_CODE}# v2` } });
    const keyBeforeSave = seed().key;
    fireEvent.click(screen.getByRole("button", { name: "Save Version" }));

    await waitFor(() => expect(mocks.create).toHaveBeenCalled());
    expect(mocks.create.mock.calls[0][0].test_mapping).toEqual(sent);
    await waitFor(() => expect(seed().key).not.toBe(keyBeforeSave));
    expect(seed().tracing.mapping).toEqual({ output: "trace.output" });
    expect(seed().dataset.mapping).toEqual({ output: "answer" });
  });

  it("leaves test_mapping out of Save Version when the panel has none", async () => {
    mocks.create.mockResolvedValue({ id: "v2", version_number: 2 });
    render(<EvalDetailPage />);
    await waitFor(() => expect(codeBox()).toHaveValue(SAVED_CODE));
    await new Promise((resolve) => setTimeout(resolve, 120));
    fireEvent.change(codeBox(), { target: { value: `${SAVED_CODE}# v2` } });
    fireEvent.click(screen.getByRole("button", { name: "Save Version" }));

    await waitFor(() => expect(mocks.create).toHaveBeenCalled());
    expect(mocks.create.mock.calls[0][0]).not.toHaveProperty("test_mapping");
  });

  it("does not re-seed (and so reset) the panel when Test Evaluation runs", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(seed()).toBeTruthy());
    await waitFor(() => expect(testButton()).toBeEnabled());
    const keyBeforeTest = seed().key;

    fireEvent.click(testButton());
    await waitFor(() => expect(mocks.runTest).toHaveBeenCalled());
    expect(seed().key).toBe(keyBeforeTest);
  });
});

describe("A test whose result never arrives", () => {
  it("stops showing as running after a minute", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(testButton()).toBeEnabled());
    vi.useFakeTimers({ shouldAdvanceTime: true });

    fireEvent.click(testButton());
    await waitFor(() => expect(mocks.runTest).toHaveBeenCalled());
    expect(testButton()).toHaveTextContent("Running...");

    await act(async () => {
      vi.advanceTimersByTime(59000);
    });
    expect(testButton()).toHaveTextContent("Running...");
    await act(async () => {
      vi.advanceTimersByTime(1500);
    });
    expect(testButton()).toHaveTextContent("Test Evaluation");
    expect(testButton()).toBeEnabled();
  });

  it("an earlier test's timer does not end a later test", async () => {
    render(<EvalDetailPage />);
    await waitFor(() => expect(testButton()).toBeEnabled());
    vi.useFakeTimers({ shouldAdvanceTime: true });

    // First test finishes normally.
    fireEvent.click(testButton());
    await waitFor(() => expect(mocks.runTest).toHaveBeenCalledTimes(1));
    act(() => lastPlaygroundProps().onTestResult(true, { output: "Passed" }));
    await waitFor(() => expect(testButton()).toBeEnabled());

    // A second test starts 50 s later and is still running when the first
    // test's minute would have run out.
    await act(async () => {
      vi.advanceTimersByTime(50000);
    });
    fireEvent.click(testButton());
    await waitFor(() => expect(mocks.runTest).toHaveBeenCalledTimes(2));
    await act(async () => {
      vi.advanceTimersByTime(15000);
    });
    expect(testButton()).toHaveTextContent("Running...");
    expect(testButton()).toBeDisabled();
  });
});
