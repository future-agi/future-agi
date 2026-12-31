import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import EvalCreatePage from "../EvalCreatePage";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  notify: vi.fn(),
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPut: vi.fn(),
  useParams: vi.fn(() => ({})),
  useAuthContext: vi.fn(() => ({ role: "Owner" })),
  updateMutate: vi.fn(),
  updateMutateAsync: vi.fn(),
  publishNewMutateAsync: vi.fn(),
  useFeatureLocked: vi.fn(() => ({ locked: false, isLoading: false })),
  useFeatureDenied: vi.fn(() => false),
  fewShotProps: null,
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
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: mocks.useAuthContext,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
}));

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
    post: (...args) => mocks.axiosPost(...args),
    put: (...args) => mocks.axiosPut(...args),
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
vi.mock("../FewShotExamples", () => ({
  default: (props) => {
    mocks.fewShotProps = props;
    return (
      <div data-testid="few-shot-selector">
        {props.selectedDatasets.map((ds) => ds.name).join(",")}
      </div>
    );
  },
}));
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
vi.mock("src/components/iconify", () => ({ default: () => null }));

beforeEach(() => {
  vi.clearAllMocks();
  mocks.fewShotProps = null;
  mocks.useParams.mockReturnValue({});
  mocks.axiosPost.mockResolvedValue({
    data: { result: { id: "eval-1" } },
  });
});

afterEach(() => {
  cleanup();
});

describe("EvalCreatePage few-shot and ground-truth parity across Agents and LLM-As-A-Judge", () => {
  it("renders FewShotExamples on both Agents and LLM-As-A-Judge tabs and preserves selection across switches", async () => {
    render(<EvalCreatePage />);

    // Defaults to Agents tab
    expect(await screen.findByTestId("few-shot-selector")).toBeInTheDocument();

    await act(async () => {
      mocks.fewShotProps.onChange([{ id: "ds-1", name: "Ground Truth" }]);
    });
    expect(screen.getByTestId("few-shot-selector")).toHaveTextContent(
      "Ground Truth",
    );

    // Switch to LLM-As-A-Judge: same selector and preserved dataset
    fireEvent.click(screen.getByRole("tab", { name: "LLM-As-A-Judge" }));
    expect(screen.getByTestId("few-shot-selector")).toHaveTextContent(
      "Ground Truth",
    );

    // Switch to Code: hidden
    fireEvent.click(screen.getByRole("tab", { name: "Code" }));
    expect(screen.queryByTestId("few-shot-selector")).not.toBeInTheDocument();

    // Switch back to Agents: still preserved
    fireEvent.click(screen.getByRole("tab", { name: "Agents" }));
    expect(screen.getByTestId("few-shot-selector")).toHaveTextContent(
      "Ground Truth",
    );
  });

  it("persists selected few_shot_examples when autosaving a draft Agent eval", async () => {
    render(<EvalCreatePage />);

    expect(await screen.findByTestId("few-shot-selector")).toBeInTheDocument();

    // Trigger a baseline render once capability defaults have settled so
    // initialSnapshotRef captures the empty form before the user selects a dataset.
    await act(async () => {
      mocks.fewShotProps.onChange([]);
    });
    await act(async () => {
      mocks.fewShotProps.onChange([{ id: "ds-1", name: "Ground Truth" }]);
    });

    await waitFor(() => expect(mocks.axiosPost).toHaveBeenCalled(), {
      timeout: 2500,
    });
    const [, payload] = mocks.axiosPost.mock.calls[0];
    expect(payload.is_draft).toBe(true);
    expect(payload.eval_type).toBe("agent");
    expect(payload.few_shot_examples).toEqual([
      { id: "ds-1", name: "Ground Truth" },
    ]);
  });
});
