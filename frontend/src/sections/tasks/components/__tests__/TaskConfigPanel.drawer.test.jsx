import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  renderHook,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { useCompositeChildrenUnionKeys } from "src/sections/evals/hooks/useCompositeChildrenKeys";
import { getDefaultTaskValues } from "../../schema";
import TaskConfigPanel from "../TaskConfigPanel";
import TaskPanels from "../task_panels";
import { defaultSamplingPolicy } from "../samplingPolicyForm";
import { productionTheme } from "./samplingContrastTestUtils";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  parentDetail: null,
  width: 1280,
  sampling: false,
  project: { data: { source: "sdk" }, isSuccess: true },
  detail: {
    data: {
      id: "template-r8",
      name: "Task drawer evaluation",
      owner: "system",
      eval_type: "llm",
      output_type: "pass_fail",
      instructions: "Grade {{evaluation_result}}",
      config: { model: "template-model" },
    },
    isLoading: false,
    isError: false,
  },
  versions: { data: { versions: [] } },
  update: { mutate: vi.fn(), mutateAsync: vi.fn() },
  createVersion: { mutateAsync: vi.fn() },
  composite: { data: null },
  attributes: {
    data: ["final_status"],
    queryReadState: "complete",
    isFetching: false,
  },
}));
vi.mock("src/utils/axios", () => ({
  readQuery: mocks.get,
  default: { get: mocks.get, post: mocks.post, patch: mocks.patch },
  endpoints: {
    develop: { eval: {
      getEvalDetail: (id) => `/evals/${id}/`,
      getCompositeDetail: (id) => `/composites/${id}/`,
    } },
    project: {
      createEvalTaskConfig: () => "/configs/",
      updateEvalTaskConfig: (id) => `/configs/${id}/`,
      samplingPreview: () => "/sample-preview/",
      getProjectById: (id) => `/projects/${id}`,
      listProjects: () => "/projects/",
      getSpansForObserveProject: () => "/spans/",
      getObservationSpan: (id) => `/span-details/${id}/`,
      getTracesForObserveProject: () => "/traces/",
      projectSessionList: () => "/sessions/",
      traceSession: "/sessions/",
      getTrace: (id) => `/traces/${id}/`,
    },
  },
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => mocks.project,
}));
vi.mock("src/sections/evals/hooks/useEvalDetail", async (original) => ({
  ...(await original()),
  useEvalDetail: () => mocks.parentDetail ?? mocks.detail,
  useUpdateEval: () => mocks.update,
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => mocks.versions,
  useCreateEvalVersion: () => mocks.createVersion,
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", async (original) => ({
  ...(await original()),
  useExecuteCompositeEvalAdhoc: () => mocks.update,
}));
vi.mock(
  "src/sections/evals/components/useExactEvalAttributeFields",
  async (original) => ({
    ...(await original()),
    useExactEvalAttributeFields: () => mocks.attributes,
  }),
);
vi.mock("src/sections/evals/hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "cloud",
    isCloud: true,
    isOSS: false,
    isEE: false,
  }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/ModalWrapper/ModalWrapper", () => ({
  default: () => null,
}));
vi.mock("../TaskFilterBar", () => ({
  default: ({ toolbarStart }) => toolbarStart || null,
}));
vi.mock("@mui/material", async (original) => ({
  ...(await original()),
  useMediaQuery: () => mocks.width <= 1100,
}));
vi.mock("../TaskSchedulingSection", async (original) => ({
  ...(await original()),
  default: () => null,
}));
vi.mock("../task_sampling_section", async (original) => {
  const actual = await original();
  return {
    ...actual,
    default: (props) => (mocks.sampling ? <actual.default {...props} /> : null),
  };
});
// Only the list data-selection surface is substituted. The production parent,
// Drawer, provider, ConfigFull and TracingTestMode and their props/styles are real.
vi.mock("src/sections/common/EvalPicker/EvalPickerList", () => ({
  default: ({ onSelectEval }) => (
    <button
      onClick={() =>
        onSelectEval({ id: "template-r8", name: "Task drawer evaluation" })
      }
    >
      Choose evaluation
    </button>
  ),
}));
vi.mock("src/sections/common/EvalPicker/EvalPickerCreateNew", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => null,
  FAGI_MODEL_VALUES: new Set(),
}));
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/DatasetTestMode", () => ({
  default: () => null,
  JsonValueTree: () => null,
}));
vi.mock("src/sections/evals/components/SimulationTestMode", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/CreateSimulationPreviewMode", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/TestPlayground", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/SpanRowList", () => ({
  default: () => null,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => null,
}));

const projectId = "00000000-0000-4000-8000-000000000901";
const row = {
  project_id: projectId,
  trace_id: "trace-r8",
  span_id: "span-r8",
  start_time: "2026-09-01T12:01:02.123456Z",
  observation_type: "SPAN",
  service_name: "test-service",
  span_attributes: { input: 1, output: 0 },
  _version: "1",
};
let draftForm;
const retainedPolicy = {
  ...defaultSamplingPolicy(),
  coordination: "project",
  panel: "keep-this-panel",
  default: { target_n: 2 },
  cell_quotas: { '["default",[]]': 2 },
};
function TaskForm({ savedTask, runType = "continuous" }) {
  const form = useForm({
    defaultValues: savedTask
      ? getDefaultTaskValues(savedTask)
      : {
          name: "Drawer task",
          project: projectId,
          rowType: "spans",
          filters: [],
          evalsDetails: [],
          samplingPolicy: retainedPolicy,
          samplingRate: 50,
          runType,
        },
  });
  draftForm = form;
  return (
    <TaskPanels
      rightPanel={
        <input aria-label="Row continuation" defaultValue="cursor-2" />
      }
      leftPanel={
        <TaskConfigPanel
          mode={savedTask ? "edit" : "create"}
          projectLocked
          initialProjectName="Project"
          control={form.control}
          getValues={form.getValues}
          setValue={form.setValue}
        />
      }
    />
  );
}
TaskForm.propTypes = {
  savedTask: PropTypes.object,
  runType: PropTypes.string,
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.width = 1280;
  mocks.sampling = false;
  mocks.parentDetail = null;
  mocks.composite.data = null;
  mocks.composite.wait = null;
  mocks.post.mockResolvedValue({
    data: {
      result: {
        strata: [
          {
            stratum: '["default",[]]',
            eligible_units: 20,
            selected_units: 2,
            selected_rows: 4,
          },
        ],
        evaluator_count: 1,
      },
    },
  });
  mocks.get.mockImplementation(async (url) => {
    if (url === `/projects/${projectId}`)
      return { data: { result: { id: projectId, source: "api" } } };
    if (url === "/spans/")
      return {
        data: {
          status: true,
          result: {
            config: [],
            table: [row],
            metadata: { total_rows: 1, has_more: false, next_cursor: null },
          },
        },
      };
    if (url === "/span-details/span-r8/")
      return { data: { status: true, result: { observation_span: row } } };
    throw new Error(`Unexpected GET ${url}`);
  });
});
describe("real task drawer style integration", () => {
  it("preserves the open evaluation drawer and unsaved mapping and retained advanced policy across 1280 → 900 → 1280", async () => {
    mocks.sampling = true;
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const tree = () => (
      <QueryClientProvider client={client}>
        <TaskForm />
      </QueryClientProvider>
    );
    const view = render(tree());
    const user = userEvent.setup();
    const before = structuredClone(draftForm.getValues("samplingPolicy"));
    expect(screen.getByLabelText("Advanced sampling settings")).toBeVisible();
    mocks.width = 900;
    view.rerender(tree());
    expect(screen.getByLabelText("Advanced sampling settings")).toBeVisible();
    expect(draftForm.getValues("samplingPolicy")).toEqual(before);
    mocks.width = 1280;
    view.rerender(tree());
    await user.click(
      screen.getByRole("radio", { name: "A percentage of matching spans" }),
    );
    await user.click(
      screen.getByRole("button", { name: "Use row percentage" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await user.click(screen.getByRole("button", { name: "Add evaluation" }));
    await user.click(
      await screen.findByRole("button", { name: "Choose evaluation" }),
    );
    const mapping = await screen.findByPlaceholderText(
      "Search or type a path (e.g. attributes.input.value)",
    );
    await waitFor(() => expect(mapping).toBeEnabled());
    await user.type(mapping, "unsaved.mapping");
    const drawer = mapping.closest(".MuiDrawer-paper");
    const continuation = screen.getByLabelText("Row continuation");
    mocks.width = 900;
    view.rerender(tree());
    expect(
      screen.getByPlaceholderText(
        "Search or type a path (e.g. attributes.input.value)",
      ),
    ).toBe(mapping);
    expect(mapping).toHaveValue("unsaved.mapping");
    expect(mapping.closest(".MuiDrawer-paper")).toBe(drawer);
    expect(drawer).toBeVisible();
    expect(screen.getByLabelText("Row continuation")).toBe(continuation);
    await user.tab();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(drawer).not.toBeInTheDocument());
    await user.click(
      screen.getByRole("radio", { name: "Pick whole groups of spans" }),
    );
    expect(draftForm.getValues("samplingPolicy")).toEqual(retainedPolicy);
    mocks.width = 1280;
    view.rerender(tree());
    expect(draftForm.getValues("samplingPolicy")).toEqual(retainedPolicy);
    view.unmount();
    client.clear();
  });
  it.each(["light", "dark"])(
    "round8 keeps the portalled mapping and keyboard focus in %s",
    async (mode) => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const view = render(
        <QueryClientProvider client={client}>
          <TaskForm />
        </QueryClientProvider>,
        { theme: productionTheme(mode) },
      );
      const user = userEvent.setup();
      await user.click(screen.getByRole("button", { name: "Add evaluation" }));
      await user.click(
        await screen.findByRole("button", { name: "Choose evaluation" }),
      );
      const input = await screen.findByPlaceholderText(
        "Search or type a path (e.g. attributes.input.value)",
      );
      await waitFor(() => expect(input).toBeEnabled());
      const paper = input.closest(".MuiDrawer-paper");
      expect(paper).toBeTruthy();
      expect(view.container).not.toContainElement(paper);
      await user.type(input, "unsaved.mapping");
      mocks.width = 900;
      view.rerender(
        <QueryClientProvider client={client}>
          <TaskForm />
        </QueryClientProvider>,
      );
      expect(
        screen.getByPlaceholderText(
          "Search or type a path (e.g. attributes.input.value)",
        ),
      ).toBe(input);
      expect(input).toHaveValue("unsaved.mapping");
      expect(paper).toBeVisible();
      // This drawer does not enable hostsFilter. Its mapping-date path is NOT a
      // reachable production control; scheduling dates are tested separately.
      expect(
        within(paper).queryByRole("button", { name: "Past 30D" }),
      ).not.toBeInTheDocument();
      expect(
        within(paper).queryByLabelText("Start Date"),
      ).not.toBeInTheDocument();
      await user.tab();
      expect(input).not.toHaveFocus();
      for (let step = 0; step < 60 && document.activeElement !== input; step++)
        await user.tab();
      expect(input).toHaveFocus();
      view.unmount();
      client.clear();
    },
  );
});

describe("historical task composite mappings", () => {
  const pathPlaceholder = "Search or type a path (e.g. attributes.input.value)";
  const bindingId = "binding-10440";

  const newClient = () => new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  function mountTask(savedTask, client = newClient()) {
    return render(
      <QueryClientProvider client={client}>
        <TaskForm runType="historical" savedTask={savedTask} />
      </QueryClientProvider>,
    );
  }

  function compositeFixture(children) {
    mocks.parentDetail = {
      data: {
        id: "template-r8",
        name: "Weighted votes",
        owner: "user",
        eval_type: "code",
        template_type: "composite",
        config: {},
      },
    };
    mocks.composite.data = {
      aggregation_function: "weighted_avg",
      children: children.map(({ id, weight, params }) => ({
        config: { params },
        child_id: id,
        child_name: id,
        eval_type: "code",
        required_keys: [],
        weight,
      })),
    };
    const get = mocks.get.getMockImplementation();
    mocks.get.mockImplementation(async (url, ...args) => {
      if (url === "/composites/template-r8/") {
        await mocks.composite.wait;
        return { data: { result: structuredClone(mocks.composite.data) } };
      }
      const child = children.find(({ id }) => url === `/evals/${id}/`);
      if (!child) return get(url, ...args);
      if (child.wait) await child.wait;
      return {
        data: {
          result: {
            id: child.id,
            owner: "user",
            eval_type: "code",
            required_keys: [],
            config: { code: child.code, language: child.language || "python" },
          },
        },
      };
    });
    mocks.post.mockResolvedValue({ data: { result: { id: bindingId } } });
    mocks.patch.mockResolvedValue({ data: { result: { id: bindingId } } });
  }

  // CustomTooltip swaps its subtree as readiness changes. Resolve the live
  // action by role at each assertion and click, just as the browser does.
  const saveAction = (scope, name = "Add Evaluation") => () =>
    scope.getByRole("button", { name, exact: true });

  const mappingSection = (scope) =>
    within(scope.getByText("Variable Mapping", { exact: true }).parentElement);

  const mappingInput = (scope, label) => {
    const field = mappingSection(scope).getByText(label, { exact: true });
    return within(field.parentElement.parentElement).getByRole("combobox");
  };

  async function selectPath(user, input, path) {
    await user.click(input);
    await user.click(await screen.findByRole("option", { name: path, exact: true }));
    expect(input).toHaveValue(path);
  }

  async function chooseComposite(user) {
    await user.click(screen.getByRole("button", { name: "Add evaluation" }));
    const choose = await screen.findByRole("button", {
      name: "Choose evaluation",
    });
    const drawer = within(choose.closest(".MuiDrawer-paper"));
    await user.click(choose);
    return drawer;
  }

  it("keeps declared-key precedence and reads a user's code signature without the task opt-in", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { staleTime: Infinity } },
    });
    const details = [
      {
        owner: "user",
        eval_type: "code",
        required_keys: [],
        config: { required_keys: ["hidden"], code: "def evaluate(vote): return vote" },
      },
      { required_keys: ["top"], config: { required_keys: ["hidden"] } },
      { config: { required_keys: ["snake"], requiredKeys: ["hidden"] } },
      { config: { requiredKeys: ["camel"] } },
    ];
    const children = details.map((detail, i) => {
      const id = `child-${i}`;
      client.setQueryData(["evals", "detail", id], detail);
      return { child_id: id };
    });
    const { result } = renderHook(() => useCompositeChildrenUnionKeys(children), {
      wrapper: ({ children: content }) => (
        <QueryClientProvider client={client}>{content}</QueryClientProvider>
      ),
    });
    expect(result.current).toEqual(["vote", "top", "snake", "camel"]);
  });

  it("saves both weighted child inputs and restores them from task detail on edit", async () => {
    let releaseChild;
    const wait = new Promise((resolve) => {
      releaseChild = resolve;
    });
    compositeFixture([
      {
        id: "first",
        weight: 1,
        code: "def evaluate(first_vote, **kwargs):\n    return float(first_vote)",
      },
      {
        id: "second",
        weight: 3,
        code: "def evaluate(second_vote, **kwargs):\n    return float(second_vote)",
        wait,
      },
    ]);
    const user = userEvent.setup();
    const firstView = mountTask();
    const drawer = await chooseComposite(user);
    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith("/evals/second/"),
    );
    expect(
      drawer.queryByRole("button", { name: "Add Evaluation" }),
    ).not.toBeInTheDocument();
    releaseChild();

    await drawer.findByPlaceholderText("Search columns or values...");
    const inputs = await drawer.findAllByPlaceholderText(pathPlaceholder);
    expect(inputs).toHaveLength(2);
    const add = saveAction(drawer);
    await waitFor(() => expect(inputs[0]).toBeEnabled());
    await selectPath(user, inputs[0], "input");
    expect(add()).toBeDisabled();
    await selectPath(user, inputs[1], "output");
    await waitFor(() => expect(add()).toBeEnabled());
    await user.click(add());
    const mapping = { first_vote: "input", second_vote: "output" };
    const expectedBinding = expect.objectContaining({
      eval_template: "template-r8",
      mapping,
      config: expect.objectContaining({ mapping }),
    });
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith("/configs/", expectedBinding),
    );
    const [, created] = mocks.post.mock.calls.find(
      ([url]) => url === "/configs/",
    );
    firstView.unmount();

    // Start a new form and query cache with the task-detail API shape, not
    // the picker object that was still in memory when the binding was added.
    mountTask({
      name: "Historical composite",
      project_id: projectId,
      run_type: "historical",
      row_type: "spans",
      sampling_rate: 100,
      filters_applied: {},
      evals_applied: [
        {
          id: bindingId,
          template_id: created.eval_template,
          templateType: "composite",
          name: created.name,
          // A child present on the old binding was subsequently removed.
          mapping: { ...created.mapping, removed_vote: "project_id" },
          config: { ...created.config, mapping: { ...created.mapping, removed_vote: "project_id" } },
        },
      ],
    });
    await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    await screen.findByPlaceholderText("Search columns or values...");
    const restored = await screen.findAllByPlaceholderText(pathPlaceholder);
    expect(restored.map((input) => input.value)).toEqual(["input", "output"]);
    const update = saveAction(screen, "Update Evaluation");
    await waitFor(() => expect(update()).toBeEnabled());
    await user.click(update());
    await waitFor(() =>
      expect(draftForm.getValues("evalsDetails")[0]?.pendingUpdate).toEqual(
        expectedBinding,
      ),
    );
    expect(mocks.patch).not.toHaveBeenCalled();
    const updated = draftForm.getValues("evalsDetails")[0].pendingUpdate;
    expect(updated.mapping).toEqual(mapping);
    expect(updated.config.mapping).toEqual(mapping);
  });

  it("uses executable entry points, optional overrides and each child's own static params", async () => {
    compositeFixture([
      {
        id: "configured", weight: 1, params: { vote: 1, zero: 0, enabled: false },
        code: "# def evaluate(wrong):\ndef main(vote, zero, enabled, cutoff=0.5, **kwargs):\n    return vote",
      },
      {
        id: "mapped", weight: 1,
        code: "# def evaluate(stale):\ndef main(vote, **kwargs):\n    return vote",
      },
      {
        id: "js", weight: 1, language: "javascript",
        code: "function main({ obsolete }) { return obsolete; }\nfunction evaluate({ vote, threshold = 0.5 }) { return vote >= threshold; }",
      },
    ]);
    const view = mountTask();
    const user = userEvent.setup();
    const drawer = await chooseComposite(user);
    await drawer.findByPlaceholderText("Search columns or values...");
    const inputs = await drawer.findAllByPlaceholderText(pathPlaceholder);
    expect(inputs).toHaveLength(3);
    expect(drawer.getByText("cutoff (optional)")).toBeVisible();
    expect(drawer.getByText("threshold (optional)")).toBeVisible();
    const add = saveAction(drawer);
    expect(add()).toBeDisabled();
    const vote = mappingInput(drawer, "vote");
    await waitFor(() => expect(vote).toBeEnabled());
    await selectPath(user, vote, "input");
    await waitFor(() => expect(add()).toBeEnabled());
    await user.click(add());
    await waitFor(() => expect(mocks.post).toHaveBeenCalledWith("/configs/", expect.any(Object)));
    const [, body] = mocks.post.mock.calls.find(([url]) => url === "/configs/");
    expect(body.mapping).toEqual({ vote: "input" });
    expect(body.config.mapping).toEqual(body.mapping);
    view.unmount();

    mountTask({
      project_id: projectId, run_type: "historical", row_type: "spans",
      filters_applied: {}, sampling_rate: 100,
      evals_applied: [{ ...body, id: bindingId, template_id: body.eval_template }],
    });
    await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    await screen.findByPlaceholderText("Search columns or values...");
    const threshold = mappingInput(screen, "threshold (optional)");
    expect(threshold).toHaveValue("");
    const update = saveAction(screen, "Update Evaluation");
    await waitFor(() => expect(update()).toBeEnabled());
    await selectPath(user, threshold, "output");
    await user.click(update());
    await waitFor(() =>
      expect(draftForm.getValues("evalsDetails")[0]?.pendingUpdate).toEqual(
        expect.any(Object),
      ),
    );
    expect(mocks.patch).not.toHaveBeenCalled();
    const edited = draftForm.getValues("evalsDetails")[0].pendingUpdate;
    expect(edited.mapping).toEqual({ vote: "input", threshold: "output" });
    expect(edited.config.mapping).toEqual(edited.mapping);
  });

  it("does not mistake an unrecognized entry point for a verified input-free one", async () => {
    compositeFixture([{ id: "unknown", weight: 1, code: "# def evaluate(): pass" }]);
    mountTask();
    const user = userEvent.setup();
    const drawer = await chooseComposite(user);
    expect(await drawer.findByText(/Cannot determine child inputs/)).toBeVisible();
    expect(drawer.getByRole("button", { name: "Add Evaluation" })).toBeDisabled();
    expect(mocks.post).not.toHaveBeenCalledWith("/configs/", expect.anything());
  });

  it("keeps edits during warm schema refresh and retry, then saves only current keys", async () => {
    const child = { id: "changing", weight: 1, code: "def evaluate(vote, old): return vote" };
    compositeFixture([child]);
    const client = newClient();
    mountTask(undefined, client);
    const user = userEvent.setup();
    const drawer = await chooseComposite(user);
    await drawer.findByPlaceholderText("Search columns or values...");
    const [vote, old] = await drawer.findAllByPlaceholderText(pathPlaceholder);
    await waitFor(() => expect(vote).toBeEnabled());
    await selectPath(user, vote, "output");
    await selectPath(user, old, "input");
    const add = saveAction(drawer);
    await waitFor(() => expect(add()).toBeEnabled());

    let finishParent;
    mocks.composite.wait = new Promise((resolve) => { finishParent = resolve; });
    act(() => { void client.invalidateQueries({ queryKey: ["evals", "composite", "template-r8"] }); });
    await waitFor(() => expect(add()).toBeDisabled());
    expect(vote).toHaveValue("output");
    finishParent();
    await waitFor(() => expect(add()).toBeEnabled());

    let failChild;
    child.wait = new Promise((_, reject) => { failChild = reject; });
    act(() => { void client.invalidateQueries({ queryKey: ["evals", "detail", child.id] }); });
    await waitFor(() => expect(add()).toBeDisabled());
    await expect(user.click(add())).rejects.toThrow(/pointer-events: none/);
    expect(mocks.post).not.toHaveBeenCalledWith("/configs/", expect.anything());
    failChild(new Error("child unavailable"));
    const retry = await drawer.findByRole("button", { name: "Retry loading inputs" });
    expect(add()).toBeDisabled();
    expect(vote).toHaveValue("output");
    child.wait = null;
    child.code = "def evaluate(vote, replacement): return vote";
    await user.click(retry);
    await mappingSection(drawer).findByText("replacement");
    expect(mappingSection(drawer).queryByText("old")).not.toBeInTheDocument();
    expect(vote).toHaveValue("output");
    expect(add()).toBeDisabled();
    const [, replacement] = drawer.getAllByPlaceholderText(pathPlaceholder);
    await selectPath(user, replacement, "input");
    await waitFor(() => expect(add()).toBeEnabled());
    await user.click(add());
    await waitFor(() => expect(mocks.post).toHaveBeenCalledWith("/configs/", expect.any(Object)));
    const [, body] = mocks.post.mock.calls.find(([url]) => url === "/configs/");
    expect(body.mapping).toEqual({ vote: "output", replacement: "input" });
    expect(body.config.mapping).toEqual(body.mapping);
  });

  it("uses top-level JS entry points and requires an object with only nested defaults", async () => {
    compositeFixture([
      {
        id: "same-line", weight: 1, language: "javascript",
        code: "function main() {} function evaluate({vote, settings: {cutoff = 0.5}, extras: {limit} = {}}) { return vote; }",
      },
      {
        id: "scoped", weight: 1, language: "javascript",
        code: `// function evaluate({ghost}) {}
          const example = "function evaluate({ghost}) {}";
          function main({other}) {
            function evaluate() { return 0; }
            return other;
          }`,
      },
    ]);
    mountTask();
    const user = userEvent.setup();
    const drawer = await chooseComposite(user);
    await drawer.findByPlaceholderText("Search columns or values...");
    const add = saveAction(drawer);
    expect(drawer.getAllByPlaceholderText(pathPlaceholder)).toHaveLength(4);
    expect(mappingInput(drawer, "extras (optional)")).toHaveValue("");
    await selectPath(user, mappingInput(drawer, "vote"), "input");
    await selectPath(user, mappingInput(drawer, "other"), "output");
    expect(add()).toBeDisabled();
    await selectPath(user, mappingInput(drawer, "settings"), "input");
    await waitFor(() => expect(add()).toBeEnabled());
    await user.click(add());
    await waitFor(() => expect(mocks.post).toHaveBeenCalledWith("/configs/", expect.any(Object)));
    const [, body] = mocks.post.mock.calls.find(([url]) => url === "/configs/");
    expect(body.mapping).toEqual({ vote: "input", other: "output", settings: "input" });
    expect(body.config.mapping).toEqual(body.mapping);
  });

  const savedTaskWithMapping = (mapping) => ({
    name: "Saved composite", project_id: projectId, run_type: "historical",
    row_type: "spans", filters_applied: {}, sampling_rate: 100,
    evals_applied: [{
      id: bindingId, template_id: "template-r8", templateType: "composite",
      name: "Weighted votes", mapping, config: { mapping },
    }],
  });

  it("restores unseen saved overrides and actual edits after an initially warm partial schema", async () => {
    let releaseParent, releaseChild;
    const child = { id: "warm", weight: 1, code: "def evaluate(vote): return vote" };
    const optional = {
      id: "returning", weight: 1, code: "def main(cutoff=0.5): return cutoff",
      wait: new Promise((resolve) => { releaseChild = resolve; }),
    };
    compositeFixture([child, optional]);
    mocks.composite.wait = new Promise((resolve) => { releaseParent = resolve; });
    const client = newClient();
    client.setQueryData(["evals", "composite", "template-r8"], {
      ...mocks.composite.data, children: [mocks.composite.data.children[0]],
    });
    client.setQueryData(["evals", "detail", child.id], {
      owner: "user", eval_type: "code", config: { code: child.code },
    });
    mountTask(savedTaskWithMapping({ vote: "input", cutoff: "retained.path" }), client);
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    await screen.findByPlaceholderText("Search columns or values...");
    const update = saveAction(screen, "Update Evaluation");
    expect(update()).toBeDisabled();
    await selectPath(user, mappingInput(screen, "vote"), "output");
    releaseParent();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith("/evals/returning/"));
    expect(mocks.patch).not.toHaveBeenCalled();
    releaseChild();
    await screen.findByText("cutoff (optional)");
    expect(mappingInput(screen, "vote")).toHaveValue("output");
    expect(mappingInput(screen, "cutoff (optional)")).toHaveValue("retained.path");
    await waitFor(() => expect(update()).toBeEnabled());
    await user.click(update());
    await waitFor(() =>
      expect(draftForm.getValues("evalsDetails")[0]?.pendingUpdate).toEqual(
        expect.any(Object),
      ),
    );
    expect(mocks.patch).not.toHaveBeenCalled();
    const body = draftForm.getValues("evalsDetails")[0].pendingUpdate;
    expect(body.mapping).toEqual({ vote: "output", cutoff: "retained.path" });
    expect(body.config.mapping).toEqual(body.mapping);
  });

  it.each(["Add", "Update"])("submits an optional path pasted immediately before %s", async (action) => {
    compositeFixture([{ id: "optional", weight: 1, code: "def evaluate(cutoff=0.5): return cutoff" }]);
    const editing = action === "Update";
    mountTask(editing ? savedTaskWithMapping({ cutoff: "old.path" }) : undefined);
    const user = userEvent.setup();
    if (editing) await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    else await chooseComposite(user);
    const preview = await screen.findByPlaceholderText("Search columns or values...");
    const drawer = within(preview.closest(".MuiDrawer-paper"));
    const save = saveAction(drawer, `${action} Evaluation`);
    await waitFor(() => expect(save()).toBeEnabled());
    const field = mappingInput(drawer, "cutoff (optional)");
    await user.click(field);
    // Same turn as the native input event from paste: no blur, selection,
    // timer advance, or wait for the attribute-search debounce before Save.
    fireEvent.input(field, { inputType: "insertFromPaste", data: "fresh.path", target: { value: "fresh.path" } });
    fireEvent.click(save());
    if (editing) {
      await waitFor(() =>
        expect(draftForm.getValues("evalsDetails")[0]?.pendingUpdate).toEqual(
          expect.any(Object),
        ),
      );
      expect(mocks.patch).not.toHaveBeenCalled();
      const body = draftForm.getValues("evalsDetails")[0].pendingUpdate;
      expect(body.mapping).toEqual({ cutoff: "fresh.path" });
      expect(body.config.mapping).toEqual(body.mapping);
    } else {
      await waitFor(() =>
        expect(mocks.post).toHaveBeenCalledWith("/configs/", expect.any(Object)),
      );
      const [, body] = mocks.post.mock.calls.find(
        ([endpoint]) => endpoint === "/configs/",
      );
      expect(body.mapping).toEqual({ cutoff: "fresh.path" });
      expect(body.config.mapping).toEqual(body.mapping);
    }
  });

  it("executes a task preview with static child inputs and no row paths", async () => {
    compositeFixture([{ id: "static", weight: 1, params: { vote: 0 }, code: "def evaluate(vote): return vote" }]);
    mocks.update.mutateAsync.mockResolvedValueOnce({ aggregation_enabled: true, aggregate_score: 0 });
    const user = userEvent.setup();
    mountTask();
    const drawer = await chooseComposite(user);
    await drawer.findByPlaceholderText("Search columns or values...");
    expect(drawer.queryByPlaceholderText(pathPlaceholder)).not.toBeInTheDocument();
    const test = saveAction(drawer, "Test Evaluation");
    await waitFor(() => expect(test()).toBeEnabled());
    await user.click(test());
    await waitFor(() => expect(mocks.update.mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      child_template_ids: ["static"], child_configs: { static: { params: { vote: 0 } } }, mapping: {},
    })));
    expect(await drawer.findByText("Test completed")).toBeVisible();
  });

  it("allows a resolved input-free child without inventing a mapping", async () => {
    compositeFixture([
      { id: "constant", weight: 1, code: "def evaluate(**kwargs):\n    return 1" },
    ]);
    const user = userEvent.setup();
    mountTask();
    const drawer = await chooseComposite(user);
    const add = saveAction(drawer);
    await waitFor(() => expect(add()).toBeEnabled());
    expect(drawer.queryByPlaceholderText(pathPlaceholder)).not.toBeInTheDocument();
    await user.click(add());
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith(
        "/configs/",
        expect.objectContaining({ mapping: {} }),
      ),
    );
  });
});

describe("the spend limit, run condition and result webhook", () => {
  const savedTask = {
    name: "Saved task",
    project_id: projectId,
    run_type: "continuous",
    row_type: "spans",
    sampling_rate: 100,
    filters_applied: {},
    evals_applied: [{ id: "cfg-1", name: "Groundedness", mapping: {} }],
    weekly_spend_limit_usd: "12.5",
    webhook_configured: true,
    webhook_condition: {
      eval_config_id: "cfg-1",
      operator: "lt",
      value: 0.5,
    },
  };
  const mount = (task) =>
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TaskForm savedTask={task} />
      </QueryClientProvider>,
    );

  it("offers all three on a new task", () => {
    mount();
    expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("");
    expect(
      screen.getByRole("button", { name: /Run condition/ }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Webhook URL")).toHaveValue("");
  });

  it("shows what a saved task has, without the webhook's address", () => {
    mount(savedTask);
    expect(screen.getByLabelText("Weekly spend limit")).toHaveValue("12.5");
    expect(screen.getByTestId("task-webhook-saved")).toBeInTheDocument();
    expect(screen.queryByLabelText("Webhook URL")).toBeNull();
    expect(screen.getByLabelText("Webhook evaluation")).toHaveValue("cfg-1");
    expect(screen.getByLabelText("Webhook operator")).toHaveValue("lt");
    expect(screen.getByLabelText("Webhook value")).toHaveValue("0.5");
  });

  it("keeps the decimals of an amount while it is typed", async () => {
    const user = userEvent.setup();
    mount();
    const limit = screen.getByLabelText("Weekly spend limit");
    await user.type(limit, "12.50");
    expect(limit).toHaveValue("12.50");
    await user.clear(limit);
    await user.type(limit, "1,2x.5.");
    expect(limit).toHaveValue("12.5");
  });

  it("says that session tasks take no condition and no webhook", () => {
    mount({
      ...savedTask,
      row_type: "sessions",
      webhook_configured: false,
      webhook_condition: null,
    });
    expect(screen.getByLabelText("Weekly spend limit")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run condition/ })).toBeNull();
    expect(screen.queryByLabelText("Webhook URL")).toBeNull();
    expect(
      screen.getByText("Results of session tasks are not sent to a webhook."),
    ).toBeInTheDocument();
  });
});

describe("the evaluator version a task runs", () => {
  const configId = "00000000-0000-4000-8000-0000000009c1";
  const version = (number, isDefault, model) => ({
    id: `00000000-0000-4000-8000-0000000009a${number}`,
    version_number: number,
    is_default: isDefault,
    criteria: `Prompt of version ${number}`,
    model,
    config_snapshot: { rule_prompt: `Prompt of version ${number}`, model },
    created_by_name: "",
    created_at: "2026-09-01T12:01:02Z",
  });
  const runConfig = {
    model: "picked-model",
    data_injection: { span_context: true },
    version_pin: "v1",
    pinned_version_id: version(1).id,
  };
  // One evals_applied row of EvalTaskDetailsEvalSerializer, saved by an earlier
  // release: its settings name a version, and no run of the task reads that.
  const pinnedEval = {
    id: configId,
    name: "Pinned earlier",
    pinned_version: null,
    pinned_version_number: null,
    template_id: "template-r8",
    templateId: "template-r8",
    mapping: {},
    model: "picked-model",
    config: { version_pin: "v1", mapping: {}, run_config: runConfig },
    error_localizer: false,
    evalType: "agent",
    templateType: "single",
    outputType: "pass_fail",
  };

  afterEach(() => {
    mocks.versions.data = { versions: [] };
  });

  async function openEvaluator(evaluator, { hasDefault = true } = {}) {
    mocks.parentDetail = {
      data: {
        ...mocks.detail.data,
        eval_type: "agent",
        instructions: "Grade the span",
      },
    };
    mocks.versions.data = {
      versions: [
        version(2, hasDefault, "template-model"),
        version(1, false, "picked-model"),
      ],
    };
    mocks.patch.mockResolvedValue({
      data: { status: true, result: { id: configId } },
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={client}>
        <TaskForm
          savedTask={{
            name: "Task with a pick",
            project_id: projectId,
            run_type: "historical",
            row_type: "spans",
            sampling_rate: 100,
            filters_applied: {},
            evals_applied: [evaluator],
          }}
        />
      </QueryClientProvider>,
    );
    await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    await screen.findByTestId("eval-picker-pin-status");
    return user;
  }

  const status = () => screen.getByTestId("eval-picker-pin-status");
  const choose = async (option) => {
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Saved eval version" }),
    );
    fireEvent.click(
      within(await screen.findByRole("listbox")).getByRole("option", {
        name: option,
      }),
    );
  };
  // Stages the drawer edit on the form and returns the draft payload handed to
  // TaskDetailPage (`eval_config_updates: [{ id, ...pendingUpdate }]`).
  const save = async (user) => {
    const update = () =>
      screen.getByRole("button", { name: "Update Evaluation" });
    await waitFor(() => expect(update()).toBeEnabled());
    await user.click(update());
    await waitFor(() => {
      expect(
        screen.queryByTestId("eval-picker-pin-status"),
      ).not.toBeInTheDocument();
      expect(draftForm.getValues("evalsDetails")[0]?.pendingUpdate).toEqual(
        expect.any(Object),
      );
    });
    expect(mocks.patch).not.toHaveBeenCalled();
    return draftForm.getValues("evalsDetails")[0].pendingUpdate;
  };
  const stagedUpdateEntry = () => {
    const item = draftForm.getValues("evalsDetails")[0];
    return { id: item.id, ...item.pendingUpdate };
  };

  // Older evaluators can have saved versions and none marked as the default.
  it.each([true, false])(
    "shows an earlier pick that never ran as the default version, and saves it so (default version marked: %s)",
    async (hasDefault) => {
      const user = await openEvaluator(pinnedEval, { hasDefault });
      expect(status()).toHaveTextContent("Auto · Default (V2)");
      expect(screen.queryByText(/V1 · pinned/)).not.toBeInTheDocument();

      const body = await save(user);
      expect(body).toHaveProperty("pinned_version", null);
      expect(stagedUpdateEntry()).toMatchObject({
        id: configId,
        eval_template: "template-r8",
        pinned_version: null,
      });
      expect(body.config).not.toHaveProperty("version_pin");
      expect(body.config.run_config).not.toHaveProperty("version_pin");
      expect(body.config.run_config).not.toHaveProperty("pinned_version_id");
      // The model stays the one the card shows and the runs use.
      expect(body.model).toBe("picked-model");
    },
  );

  it("saves the chosen version with its own model, shows it on reopening, and clears it back to Default version", async () => {
    const user = await openEvaluator({
      ...pinnedEval,
      model: "template-model",
      config: {
        mapping: {},
        run_config: {
          model: "template-model",
          data_injection: { span_context: true },
        },
      },
    });
    await choose(/^V1\b/);
    await waitFor(() => expect(status()).toHaveTextContent("Pinned · V1"));

    const body = await save(user);
    expect(body).toHaveProperty("pinned_version", version(1).id);
    expect(stagedUpdateEntry()).toMatchObject({
      id: configId,
      eval_template: "template-r8",
      model: "picked-model",
      pinned_version: version(1).id,
    });
    expect(body.model).toBe("picked-model");
    expect(body.config.run_config.model).toBe("picked-model");
    expect(body.config.run_config).not.toHaveProperty("pinned_version_id");

    expect(await screen.findByText("V1 · pinned")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit evaluation" }));
    expect(
      await screen.findByTestId("eval-picker-pin-status"),
    ).toHaveTextContent("Pinned · V1");

    await choose(/Default version/);
    await waitFor(() =>
      expect(status()).toHaveTextContent("Auto · Default (V2)"),
    );
    const cleared = await save(user);
    expect(cleared).toHaveProperty("pinned_version", null);
    expect(stagedUpdateEntry()).toMatchObject({
      id: configId,
      eval_template: "template-r8",
      pinned_version: null,
    });
    expect(draftForm.getValues("evalsDetails")[0]).toMatchObject({
      id: configId,
      pinned_version: null,
      pinned_version_number: null,
    });
    expect(screen.queryByText("V1 · pinned")).not.toBeInTheDocument();
  });

  it("reopens on the stored version, and choosing the default version removes it", async () => {
    const user = await openEvaluator({
      ...pinnedEval,
      pinned_version: version(1).id,
      pinned_version_number: 1,
    });
    expect(screen.getByText("V1 · pinned")).toBeInTheDocument();
    await waitFor(() => expect(status()).toHaveTextContent("Pinned · V1"));

    await choose(/Default version/);
    await waitFor(() =>
      expect(status()).toHaveTextContent("Auto · Default (V2)"),
    );
    const body = await save(user);
    expect(body).toHaveProperty("pinned_version", null);
    expect(stagedUpdateEntry()).toMatchObject({
      id: configId,
      eval_template: "template-r8",
      pinned_version: null,
    });
    expect(body.config).not.toHaveProperty("version_pin");
    expect(body.config.run_config).not.toHaveProperty("version_pin");
    expect(body.config.run_config).not.toHaveProperty("pinned_version_id");
    expect(screen.queryByText("V1 · pinned")).not.toBeInTheDocument();
  });

  it("says that another choice of version evaluates and bills the task's results again", async () => {
    const note = /already has are evaluated again.*billed again/;
    const user = await openEvaluator(pinnedEval);
    expect(screen.queryByText(note)).toBeNull();

    // The version that runs by default already: the results still carry the
    // earlier choice.
    await choose(/^V2\b/);
    expect(await screen.findByText(note)).toBeInTheDocument();
    await choose(/Default version/);
    await waitFor(() => expect(screen.queryByText(note)).toBeNull());

    await choose(/^V1\b/);
    expect(await screen.findByText(note)).toBeInTheDocument();
    expect((await save(user)).pinned_version).toBe(version(1).id);
  });
});
