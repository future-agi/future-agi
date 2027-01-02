import React, { forwardRef } from "react";
import PropTypes from "prop-types";
import { Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  announceToolDone,
  useRefreshShownData,
} from "src/sections/falcon-ai/helpers/falconChanges";
import EvalDetailPage from "../EvalDetailPage";

const mocks = vi.hoisted(() => ({
  axios: {
    get: vi.fn(),
    put: vi.fn(),
    post: vi.fn(),
  },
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
  useErrorLocalizationAvailable: () => true,
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({ handleError: vi.fn() }),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: mocks.axios,
}));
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
vi.mock("../InstructionEditor", () => ({ default: () => null }));
vi.mock("../CodeEditor", () => ({ default: () => null }));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("../DatasetTestMode", () => ({
  default: forwardRef(function DatasetTestModeStub() {
    return null;
  }),
}));
vi.mock("../TracingTestMode", () => ({
  default: forwardRef(function TracingTestModeStub() {
    return null;
  }),
}));
vi.mock("../SimulationTestMode", () => ({
  default: forwardRef(function SimulationTestModeStub() {
    return null;
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useCompositeDetail: () => ({}),
  useUpdateCompositeEval: () => ({}),
  useExecuteCompositeEval: () => ({}),
  useExecuteCompositeEvalAdhoc: () => ({}),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../FewShotExamples", () => ({ default: () => null }));
vi.mock("../CodeEvalEditor", () => ({ default: () => null }));
vi.mock("../CompositeDetailPanel", () => ({ default: () => null }));
vi.mock("../EvalFeedbackTab", () => ({ default: () => null }));
vi.mock("../EvalGroundTruthTab", () => ({ default: () => null }));
vi.mock("../EvalUsageTab", () => ({ default: () => null }));
vi.mock("../BulkDeleteDialog", () => ({ default: () => null }));
vi.mock("../VersionBadge", () => {
  const VersionBadgeStub = ({ version }) => (
    <span data-testid="version-badge">{version}</span>
  );
  VersionBadgeStub.propTypes = { version: PropTypes.string };
  return { default: VersionBadgeStub };
});

const EVAL_ID = "eval-1";

const V1_VERSION = {
  id: "v1",
  version_number: 1,
  is_default: false,
  model: "turing_large",
  criteria: "Saved V1: check {{input}}",
  output_type_normalized: "pass_fail",
  pass_threshold: 0.4,
  multi_choice: false,
  error_localizer_enabled: false,
  config_snapshot: {
    output: "Pass/Fail",
    eval_type_id: "CustomPromptEvaluator",
    rule_prompt: "Saved V1: check {{input}}",
    model: "turing_large",
  },
};

const V2_VERSION = {
  id: "v2",
  version_number: 2,
  is_default: true,
  model: "turing_large",
  criteria: "Saved V2: check {{input}}",
  output_type_normalized: "pass_fail",
  pass_threshold: 0.9,
  multi_choice: true,
  error_localizer_enabled: true,
  config_snapshot: {
    output: "Pass/Fail",
    eval_type_id: "CustomPromptEvaluator",
    rule_prompt: "Saved V2: check {{input}}",
    model: "turing_large",
    multi_choice: true,
  },
};

const V2_DETAIL = {
  id: EVAL_ID,
  name: "Single eval",
  owner: "user",
  eval_type: "llm",
  instructions: "Saved V2: check {{input}}",
  model: "turing_large",
  output_type: "pass_fail",
  pass_threshold: 0.9,
  multi_choice: true,
  error_localizer_enabled: true,
  current_version: "V2",
  has_unsaved_changes: false,
  description: "",
  tags: [],
  config: {
    output: "Pass/Fail",
    eval_type_id: "CustomPromptEvaluator",
    rule_prompt: "Saved V2: check {{input}}",
    model: "turing_large",
    multi_choice: true,
  },
};

const V1_DETAIL = {
  ...V2_DETAIL,
  instructions: "Saved V1: check {{input}}",
  pass_threshold: 0.4,
  multi_choice: false,
  error_localizer_enabled: false,
  current_version: "V1",
  config: {
    output: "Pass/Fail",
    eval_type_id: "CustomPromptEvaluator",
    rule_prompt: "Saved V1: check {{input}}",
    model: "turing_large",
  },
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function renderEvalPage(
  route = `/dashboard/evaluations/${EVAL_ID}?v=2`,
  layout = null,
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return renderWithRouter(
    <QueryClientProvider client={queryClient}>
      {layout}
      <Routes>
        <Route
          path="/dashboard/evaluations/:evalId"
          element={<EvalDetailPage />}
        />
      </Routes>
    </QueryClientProvider>,
    { route },
  );
}

const getTestActionButton = () =>
  screen
    .getAllByRole("button", { name: "Test Evaluation" })
    .find((btn) => btn.classList.contains("MuiButton-root"));

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal(
    "fetch",
    vi.fn(() => {
      throw new Error("Unexpected network request");
    }),
  );
});

afterEach(() => vi.unstubAllGlobals());

describe("EvalDetailPage Set as Default for single evaluators", () => {
  it("switches to V1 immediately while refetches are pending and runs unedited Test with zero graded diff", async () => {
    let setDefaultStarted = false;
    const deferredDetail = deferred();
    const deferredVersions = deferred();
    const updatePayloads = [];

    mocks.axios.get.mockImplementation((url) => {
      if (url.includes("/detail/")) {
        if (!setDefaultStarted) {
          return Promise.resolve({ data: { result: V2_DETAIL } });
        }
        return deferredDetail.promise;
      }
      if (url.includes("/versions/")) {
        if (!setDefaultStarted) {
          return Promise.resolve({
            data: {
              result: {
                template_id: EVAL_ID,
                versions: [V2_VERSION, V1_VERSION],
                total: 2,
              },
            },
          });
        }
        return deferredVersions.promise;
      }
      return Promise.resolve({ data: { result: {} } });
    });

    mocks.axios.put.mockImplementation((url, body) => {
      if (url.includes("/set-default/")) {
        setDefaultStarted = true;
        return Promise.resolve({
          data: { result: { ...V1_VERSION, is_default: true } },
        });
      }
      if (url.includes("/update/")) {
        updatePayloads.push(body);
        return Promise.resolve({ data: { result: V1_DETAIL } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    mocks.axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          output: "Passed",
          reason: "V1 ok",
          ran_working_copy: true,
        },
      },
    });

    const user = userEvent.setup();
    renderEvalPage();

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V2: check {{input}}",
      ),
    );
    expect(screen.getByTestId("version-badge")).toHaveTextContent("V2");

    await user.click(screen.getByRole("button", { name: "Versions" }));
    const actions = await screen.findAllByRole("button", { name: "Actions" });
    await user.click(actions[1]);
    await user.click(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: "Set as Default",
      }),
    );

    // Immediately after PUT resolves (while GET /versions/ and GET /detail/ are still pending):
    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get("v")).toBe("1"),
    );
    expect(screen.getByTestId("version-badge")).toHaveTextContent("V1");
    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Saved V1: check {{input}}",
    );
    expect(
      screen.queryByText(/Edit and save to create a new version\./),
    ).toBeNull();
    expect(getTestActionButton()).toBeEnabled();
    expect(screen.getByRole("button", { name: "Save Version" })).toBeDisabled();
    expect(screen.queryByTestId("unsaved-changes-badge")).toBeNull();

    // Now resolve the deferred background refetches.
    await act(async () => {
      deferredVersions.resolve({
        data: {
          result: {
            template_id: EVAL_ID,
            versions: [
              { ...V2_VERSION, is_default: false },
              { ...V1_VERSION, is_default: true },
            ],
            total: 2,
          },
        },
      });
      deferredDetail.resolve({ data: { result: V1_DETAIL } });
    });

    await waitFor(() => expect(getTestActionButton()).toBeEnabled());
    await user.click(getTestActionButton());

    await waitFor(() => expect(updatePayloads).toHaveLength(1));
    expect(updatePayloads[0]).toEqual({ is_draft: true });
  });

  it("blocks Set as Default when the single evaluator form has unsaved edits", async () => {
    mocks.axios.get.mockImplementation((url) => {
      if (url.includes("/detail/")) {
        return Promise.resolve({ data: { result: V2_DETAIL } });
      }
      if (url.includes("/versions/")) {
        return Promise.resolve({
          data: {
            result: {
              template_id: EVAL_ID,
              versions: [V2_VERSION, V1_VERSION],
              total: 2,
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    const user = userEvent.setup();
    renderEvalPage();

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V2: check {{input}}",
      ),
    );
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Edited V2: check {{input}}" },
    });

    await user.click(screen.getByRole("button", { name: "Versions" }));
    const actions = await screen.findAllByRole("button", { name: "Actions" });
    await user.click(actions[1]);
    const item = within(screen.getByRole("menu")).getByRole("menuitem", {
      name: /Set as Default/,
    });
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveTextContent("Save or discard your changes first");
  });

  it("preserves a mid-flight edit made while Set as Default is pending", async () => {
    const pendingSetDefault = deferred();
    let v1Activated = false;

    mocks.axios.get.mockImplementation((url) => {
      if (url.includes("/detail/")) {
        return Promise.resolve({
          data: { result: v1Activated ? V1_DETAIL : V2_DETAIL },
        });
      }
      if (url.includes("/versions/")) {
        return Promise.resolve({
          data: {
            result: {
              template_id: EVAL_ID,
              versions: v1Activated
                ? [
                    { ...V2_VERSION, is_default: false },
                    { ...V1_VERSION, is_default: true },
                  ]
                : [V2_VERSION, V1_VERSION],
              total: 2,
            },
          },
        });
      }
      return Promise.resolve({ data: { result: {} } });
    });
    mocks.axios.put.mockImplementation(() => pendingSetDefault.promise);

    const user = userEvent.setup();
    renderEvalPage();

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V2: check {{input}}",
      ),
    );

    await user.click(screen.getByRole("button", { name: "Versions" }));
    const actions = await screen.findAllByRole("button", { name: "Actions" });
    await user.click(actions[1]);
    await user.click(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: "Set as Default",
      }),
    );

    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Mid-flight edit: check {{input}}" },
    });

    v1Activated = true;
    await act(async () => {
      pendingSetDefault.resolve({
        data: { result: { ...V1_VERSION, is_default: true } },
      });
    });

    await waitFor(() => {
      const banner = screen.getByText(
        /Edit and save to create a new version\./,
      );
      expect(banner).toHaveTextContent(
        "Viewing V2 config. Edit and save to create a new version.",
      );
    });
    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Mid-flight edit: check {{input}}",
    );
    expect(screen.getByRole("button", { name: "Save Version" })).toBeEnabled();
  });

  it("sends zero graded diff when Test Evaluation is clicked before GET /detail/ resolves after Set as Default", async () => {
    let setDefaultStarted = false;
    const deferredDetail = deferred();
    const deferredVersions = deferred();
    const updatePayloads = [];

    mocks.axios.get.mockImplementation((url) => {
      if (url.includes("/detail/")) {
        if (!setDefaultStarted) {
          return Promise.resolve({ data: { result: V2_DETAIL } });
        }
        return deferredDetail.promise;
      }
      if (url.includes("/versions/")) {
        if (!setDefaultStarted) {
          return Promise.resolve({
            data: {
              result: {
                template_id: EVAL_ID,
                versions: [V2_VERSION, V1_VERSION],
                total: 2,
              },
            },
          });
        }
        return deferredVersions.promise;
      }
      return Promise.resolve({ data: { result: {} } });
    });

    mocks.axios.put.mockImplementation((url, body) => {
      if (url.includes("/set-default/")) {
        setDefaultStarted = true;
        return Promise.resolve({
          data: { result: { ...V1_VERSION, is_default: true } },
        });
      }
      if (url.includes("/update/")) {
        updatePayloads.push(body);
        return Promise.resolve({ data: { result: V1_DETAIL } });
      }
      return Promise.resolve({ data: { result: {} } });
    });

    mocks.axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          output: "Passed",
          reason: "V1 ok",
          ran_working_copy: true,
        },
      },
    });

    const user = userEvent.setup();
    renderEvalPage();

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V2: check {{input}}",
      ),
    );

    await user.click(screen.getByRole("button", { name: "Versions" }));
    const actions = await screen.findAllByRole("button", { name: "Actions" });
    await user.click(actions[1]);
    await user.click(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: "Set as Default",
      }),
    );

    await waitFor(() =>
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V1: check {{input}}",
      ),
    );

    // Click Test Evaluation BEFORE GET /detail/ or GET /versions/ resolves.
    await user.click(getTestActionButton());
    await waitFor(() => expect(updatePayloads).toHaveLength(1));
    expect(updatePayloads[0]).toEqual({ is_draft: true });

    // Resolving versions before detail must not revert the form back to stale V2.
    await act(async () => {
      deferredVersions.resolve({
        data: {
          result: {
            template_id: EVAL_ID,
            versions: [
              { ...V2_VERSION, is_default: false },
              { ...V1_VERSION, is_default: true },
            ],
            total: 2,
          },
        },
      });
    });
    expect(screen.getByLabelText("Instructions")).toHaveValue(
      "Saved V1: check {{input}}",
    );
    expect(screen.queryByTestId("unsaved-changes-badge")).toBeNull();
  });

  it.each(["resolve-on-other-tab", "resolve-after-return"])(
    "switches to V1 without a stale V2 banner when the user switches tabs while Set as Default is in flight (%s)",
    async (timing) => {
      const pendingSetDefault = deferred();
      let v1Activated = false;

      mocks.axios.get.mockImplementation((url) => {
        if (url.includes("/detail/")) {
          return Promise.resolve({
            data: { result: v1Activated ? V1_DETAIL : V2_DETAIL },
          });
        }
        if (url.includes("/versions/")) {
          return Promise.resolve({
            data: {
              result: {
                template_id: EVAL_ID,
                versions: v1Activated
                  ? [
                      { ...V2_VERSION, is_default: false },
                      { ...V1_VERSION, is_default: true },
                    ]
                  : [V2_VERSION, V1_VERSION],
                total: 2,
              },
            },
          });
        }
        return Promise.resolve({ data: { result: {} } });
      });
      mocks.axios.put.mockImplementation((url) => {
        if (url.includes("/set-default/")) {
          return pendingSetDefault.promise;
        }
        return Promise.resolve({ data: { result: {} } });
      });

      const user = userEvent.setup();
      renderEvalPage();

      await waitFor(() =>
        expect(screen.getByLabelText("Instructions")).toHaveValue(
          "Saved V2: check {{input}}",
        ),
      );

      await user.click(screen.getByRole("button", { name: "Versions" }));
      const actions = await screen.findAllByRole("button", { name: "Actions" });
      await user.click(actions[1]);
      await user.click(
        within(screen.getByRole("menu")).getByRole("menuitem", {
          name: "Set as Default",
        }),
      );

      // Switch away to Usage tab, unmounting TestPlayground while PUT is in flight.
      await user.click(screen.getByRole("tab", { name: "Usage" }));

      if (timing === "resolve-after-return") {
        await user.click(screen.getByRole("tab", { name: "Eval Details" }));
      }

      v1Activated = true;
      await act(async () => {
        pendingSetDefault.resolve({
          data: { result: { ...V1_VERSION, is_default: true } },
        });
      });

      if (timing === "resolve-on-other-tab") {
        await user.click(screen.getByRole("tab", { name: "Eval Details" }));
      }

      await waitFor(() =>
        expect(new URLSearchParams(window.location.search).get("v")).toBe("1"),
      );
      expect(screen.getByTestId("version-badge")).toHaveTextContent("V1");
      expect(screen.getByLabelText("Instructions")).toHaveValue(
        "Saved V1: check {{input}}",
      );
      expect(
        screen.queryByText(/Edit and save to create a new version\./),
      ).toBeNull();
      expect(getTestActionButton()).toBeEnabled();
      expect(
        screen.getByRole("button", { name: "Save Version" }),
      ).toBeDisabled();
    },
  );
});

describe("EvalDetailPage when Falcon makes a new default version", () => {
  const FALCON = "Falcon V3: check {{input}}";
  const V3_VERSION = {
    ...V2_VERSION,
    id: "v3",
    version_number: 3,
    criteria: FALCON,
    config_snapshot: { ...V2_VERSION.config_snapshot, rule_prompt: FALCON },
  };
  const Layout = () => {
    useRefreshShownData();
    return null;
  };
  const settle = () =>
    act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 100);
      });
    });
  const open = async (query, shown = V2_VERSION) => {
    const answer = (detail, versions) =>
      mocks.axios.get.mockImplementation((url) => {
        let result = {};
        if (url.includes("/detail/")) result = detail;
        if (url.includes("/versions/"))
          result = { template_id: EVAL_ID, versions, total: versions.length };
        return Promise.resolve({ data: { result } });
      });
    answer(V2_DETAIL, [V2_VERSION, V1_VERSION]);
    renderEvalPage(`/dashboard/evaluations/${EVAL_ID}${query}`, <Layout />);
    const instructions = await screen.findByLabelText("Instructions");
    await waitFor(() => expect(instructions).toHaveValue(shown.criteria));
    return {
      instructions,
      changeByFalcon: async () => {
        answer(
          {
            ...V2_DETAIL,
            instructions: FALCON,
            current_version: "V3",
            config: { ...V2_DETAIL.config, rule_prompt: FALCON },
          },
          [V3_VERSION, { ...V2_VERSION, is_default: false }, V1_VERSION],
        );
        const before = mocks.axios.get.mock.calls.length;
        act(() => announceToolDone("update_eval_template"));
        await waitFor(
          () =>
            expect(mocks.axios.get.mock.calls.length).toBeGreaterThan(before),
          { timeout: 3000 },
        );
      },
    };
  };

  it.each(["", "?v=2"])("shows it on the open page (%s)", async (query) => {
    const { instructions, changeByFalcon } = await open(query);
    await changeByFalcon();
    await waitFor(() => expect(instructions).toHaveValue(FALCON));
    expect(screen.getByTestId("version-badge")).toHaveTextContent("3");
  });

  it("keeps what somebody has typed", async () => {
    const { instructions, changeByFalcon } = await open("");
    fireEvent.change(instructions, { target: { value: "Mine {{input}}" } });
    await changeByFalcon();
    await settle();
    expect(instructions).toHaveValue("Mine {{input}}");
  });

  it("leaves an older version open that somebody looks at", async () => {
    const { instructions, changeByFalcon } = await open("?v=1", V1_VERSION);
    await changeByFalcon();
    await settle();
    expect(instructions).toHaveValue(V1_VERSION.criteria);
  });
});
