import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, userEvent, waitFor } from "src/utils/test-utils";
import { screen, fireEvent, act } from "@testing-library/react";

import EvalPickerProvider from "./context/EvalPickerProvider";
import EvalPickerCreateNew from "./EvalPickerCreateNew";

const { capturedProps, enqueueSnackbarSpy, updateDraftSpy } = vi.hoisted(
  () => ({
    capturedProps: {
      simulation: null,
      tracing: null,
      dataset: null,
      instruction: null,
      output: null,
    },
    enqueueSnackbarSpy: vi.fn(),
    updateDraftSpy: vi.fn(async () => ({})),
  }),
);

vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.simulation = props;
    return <div data-testid="simulation-test-mode" />;
  });
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.tracing = props;
    return <div data-testid="tracing-test-mode" />;
  });
  M.displayName = "TracingTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.dataset = props;
    return <div data-testid="dataset-test-mode" />;
  });
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});

vi.mock("src/sections/evals/components/TestPlayground", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TestPlaygroundMock";
  return { default: M };
});

vi.mock("src/api/evaluations/decision-models", () => ({
  default: () => ({ data: [] }),
  decisionModelsQueryKey: ["eval-decision-models"],
}));
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => <div />,
  FAGI_MODEL_VALUES: new Set(),
}));

vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: (props) => {
    capturedProps.instruction = props;
    return <div />;
  },
}));

vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: (props) => {
    capturedProps.output = props;
    return <div />;
  },
}));

vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/CompositeDetailPanel", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: () => <div />,
}));

// Real buildApiFilterArray so the task time-window test exercises the
// actual created_at filter construction.
vi.mock(
  "src/sections/tasks/components/TaskLivePreview",
  async (importOriginal) => {
    const actual = await importOriginal();
    return { buildApiFilterArray: actual.buildApiFilterArray };
  },
);

// Transitive import of the real TaskLivePreview; its module-scope
// localStorage read breaks under the test environment.
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/hooks/useCreateEval", () => ({
  useCreateEval: () => ({
    mutateAsync: vi.fn(async () => ({ id: "draft-1" })),
  }),
}));

vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useUpdateEval: () => ({
    mutate: vi.fn(),
    mutateAsync: updateDraftSpy,
  }),
}));

vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ mutateAsync: vi.fn() }),
}));

vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
    useFeatureLocked: () => ({ locked: false, isLoading: false }),
    useFeatureDenied: () => false,
    useCapabilities: () => ({ data: undefined, isLoading: false }),
  };
});
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useSnackbar: () => ({ enqueueSnackbar: enqueueSnackbarSpy }),
  };
});

const renderWithSource = (
  source,
  { onSave = () => {}, ...providerProps } = {},
) =>
  render(
    <EvalPickerProvider
      source={source}
      sourceId="sim-1"
      sourceColumns={[]}
      existingEvals={[]}
      onEvalAdded={() => {}}
      onClose={() => {}}
      {...providerProps}
    >
      <EvalPickerCreateNew onBack={() => {}} onSave={onSave} />
    </EvalPickerProvider>,
  );

it("creates and attaches a decision rubric without dropping its connection or typed mapping", async () => {
  const onSave = vi.fn();
  const route = "decision/openrouter/openai/gpt-6-luna-decisions";
  updateDraftSpy.mockClear();
  renderWithSource("dataset", { onSave });
  await screen.findByText("Draft");
  await act(async () => {
    capturedProps.instruction.onModelChange(route);
    capturedProps.instruction.onModeChange("quick");
    capturedProps.instruction.onChange("Rate the response {{input}}");
    capturedProps.output.onOutputTypeChange("percentage");
    capturedProps.dataset.onReadyChange(true, { input: "output" });
  });
  await userEvent.type(
    screen.getByPlaceholderText("e.g. hallucination_detector"),
    "decision_quality",
  );
  expect(
    screen.getByRole("button", { name: "Save & Add Evaluation" }),
  ).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Add level" }));
  await userEvent.type(screen.getByLabelText("Level 0"), "Incorrect");
  await userEvent.click(screen.getByRole("button", { name: "Add level" }));
  await userEvent.type(screen.getByLabelText("Level 1"), "Correct");
  await userEvent.click(
    screen.getByRole("button", { name: "Save & Add Evaluation" }),
  );
  await waitFor(() => expect(onSave).toHaveBeenCalled());
  expect(updateDraftSpy).toHaveBeenCalledWith(
    expect.objectContaining({
      model: route,
      publish: true,
      jev_mapping: expect.objectContaining({
        question_type: "score",
        score: { levels: ["Incorrect", "Correct"] },
      }),
    }),
  );
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      model: route,
      config: expect.objectContaining({
        model: route,
        jev_mapping: expect.objectContaining({ question_type: "score" }),
      }),
    }),
  );
});

it.each([
  ["experiment", "My code eval"],
  ["dataset", "my_code_eval"],
])(
  "adds a newly created eval to a host of type %s as %s",
  async (source, savedName) => {
    const onSave = vi.fn();
    updateDraftSpy.mockClear();
    renderWithSource(source, { onSave });
    await screen.findByText("Draft");
    fireEvent.click(screen.getByRole("tab", { name: "Code" }));
    fireEvent.change(
      screen.getByPlaceholderText("e.g. hallucination_detector"),
      { target: { value: "my_code_eval" } },
    );
    await act(async () => {
      capturedProps.dataset.onReadyChange(true, { input: "output" });
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Save & Add Evaluation" }),
    );
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(
        expect.objectContaining({ name: savedName }),
      ),
    );
    expect(updateDraftSpy).toHaveBeenCalledWith(
      expect.objectContaining({ name: "my_code_eval", publish: true }),
    );
  },
);

describe("EvalPickerCreateNew — onReadyChange wiring (TH-5013 regression)", () => {
  beforeEach(() => {
    capturedProps.simulation = null;
    capturedProps.tracing = null;
    capturedProps.dataset = null;
  });

  it("passes onReadyChange to SimulationTestMode so canSave can flip true after mapping", () => {
    renderWithSource("simulation");
    expect(capturedProps.simulation).not.toBeNull();
    expect(typeof capturedProps.simulation.onReadyChange).toBe("function");
  });

  it("passes onReadyChange to TracingTestMode for source='tracing'", () => {
    renderWithSource("tracing");
    expect(capturedProps.tracing).not.toBeNull();
    expect(typeof capturedProps.tracing.onReadyChange).toBe("function");
  });

  it("passes onReadyChange to DatasetTestMode (regression guard for sibling sources)", () => {
    renderWithSource("dataset");
    expect(capturedProps.dataset).not.toBeNull();
    expect(typeof capturedProps.dataset.onReadyChange).toBe("function");
  });

  it("tells DatasetTestMode the evaluator type, so it offers the ranked run only where the server takes it", () => {
    renderWithSource("dataset");
    expect(capturedProps.dataset).toMatchObject({
      evalType: "agent",
      isComposite: false,
    });
  });
});

describe("EvalPickerCreateNew — task preview time window", () => {
  beforeEach(() => {
    capturedProps.tracing = null;
  });

  it("passes the task's time window to TracingTestMode as a created_at filter", () => {
    const timeWindow = {
      startDate: "2025-05-18T13:37:41.000Z",
      endDate: "2026-05-18T18:29:59.000Z",
    };
    renderWithSource("task", { sourceTimeWindow: timeWindow });

    expect(capturedProps.tracing).not.toBeNull();
    const createdAt = (capturedProps.tracing.localFilters || []).find(
      (f) => f.column_id === "created_at",
    );
    // Without this filter the backend defaults to a 30-day lookback and the
    // drawer previews empty for tasks whose data is older than that.
    expect(createdAt?.filter_config?.filter_value).toEqual([
      timeWindow.startDate,
      timeWindow.endDate,
    ]);
  });

  it("enables exact/freeSolo attribute mapping on the create-task route", () => {
    renderWithSource("task", {
      sourceId: "00000000-0000-4000-8000-000000000901",
      sourceRowType: "spans",
    });

    expect(capturedProps.tracing).not.toBeNull();
    expect(capturedProps.tracing.initialProjectId).toBe(
      "00000000-0000-4000-8000-000000000901",
    );
    expect(capturedProps.tracing.initialRowType).toBe("spans");
    expect(capturedProps.tracing.allowCustomFieldPath).toBe(true);
  });
});

// The mapping step normally reports at least one mapped input, but an eval
// stored with an empty mapping reads back as a result column and is never
// graded, so with requireInputs the save must refuse one outright.
describe("EvalPickerCreateNew — requireInputs", () => {
  beforeEach(() => {
    capturedProps.simulation = null;
    enqueueSnackbarSpy.mockClear();
  });

  const NO_INPUTS_MESSAGE =
    "This evaluation has no inputs to map, so it can't run in an environment.";

  it("blocks saving a new single eval with no inputs when requireInputs is set", async () => {
    const onSave = vi.fn();
    renderWithSource("simulation", { onSave, requireInputs: true });

    // Switch to the Code tab: its default template code is non-empty, so
    // `validate()` needs nothing else to pass for this eval type.
    fireEvent.click(screen.getByRole("tab", { name: "Code" }));
    fireEvent.change(
      screen.getByPlaceholderText("e.g. hallucination_detector"),
      { target: { value: "my_code_eval" } },
    );

    // Simulate the (mocked) SimulationTestMode reporting "ready" with an
    // empty mapping — a state the mapping step should never report; the
    // save must still refuse it.
    await act(async () => {
      capturedProps.simulation.onReadyChange(true, {});
    });

    const saveBtn = screen.getByRole("button", {
      name: "Save & Add Evaluation",
    });
    await act(async () => {
      fireEvent.click(saveBtn);
    });

    expect(onSave).not.toHaveBeenCalled();
    expect(enqueueSnackbarSpy).toHaveBeenCalledWith(
      NO_INPUTS_MESSAGE,
      expect.objectContaining({ variant: "error" }),
    );
  });

  it("saves normally when requireInputs is absent, even with an empty mapping", async () => {
    const onSave = vi.fn();
    renderWithSource("simulation", { onSave });

    fireEvent.click(screen.getByRole("tab", { name: "Code" }));
    fireEvent.change(
      screen.getByPlaceholderText("e.g. hallucination_detector"),
      { target: { value: "my_code_eval" } },
    );

    await act(async () => {
      capturedProps.simulation.onReadyChange(true, {});
    });

    const saveBtn = screen.getByRole("button", {
      name: "Save & Add Evaluation",
    });
    await act(async () => {
      fireEvent.click(saveBtn);
    });

    expect(enqueueSnackbarSpy).not.toHaveBeenCalledWith(
      NO_INPUTS_MESSAGE,
      expect.anything(),
    );
    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({ mapping: {} }),
    );
  });
});

// The new eval's name is reused as the binding name when it is added, and
// the binding name is capped at 50 characters. A longer name must be
// stopped before the template is published, not after.
describe("EvalPickerCreateNew — name length limit", () => {
  beforeEach(() => {
    capturedProps.simulation = null;
    enqueueSnackbarSpy.mockClear();
    updateDraftSpy.mockClear();
  });

  const LENGTH_ERROR = "Name must be 50 characters or fewer";

  const fillCodeEval = async (name) => {
    await screen.findByText("Draft");
    fireEvent.click(screen.getByRole("tab", { name: "Code" }));
    // fireEvent.change sets the value directly, so maxlength does not
    // truncate it and validate() sees the full name.
    fireEvent.change(
      screen.getByPlaceholderText("e.g. hallucination_detector"),
      { target: { value: name } },
    );
    await act(async () => {
      capturedProps.simulation.onReadyChange(true, { input: "output" });
    });
    await act(async () => {
      fireEvent.click(
        screen.getByRole("button", { name: "Save & Add Evaluation" }),
      );
    });
  };

  it("limits the name input to 50 characters", () => {
    renderWithSource("simulation");
    expect(
      screen.getByPlaceholderText("e.g. hallucination_detector"),
    ).toHaveAttribute("maxlength", "50");
  });

  it("blocks a name longer than 50 characters before publishing", async () => {
    const onSave = vi.fn();
    renderWithSource("simulation", { onSave });

    await fillCodeEval("a".repeat(51));

    expect(await screen.findByText(LENGTH_ERROR)).toBeInTheDocument();
    expect(onSave).not.toHaveBeenCalled();
    expect(updateDraftSpy).not.toHaveBeenCalledWith(
      expect.objectContaining({ publish: true }),
    );
  });

  it("saves a name of exactly 50 characters", async () => {
    const onSave = vi.fn();
    const name = "a".repeat(50);
    renderWithSource("simulation", { onSave });

    await fillCodeEval(name);

    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ name })),
    );
    expect(screen.queryByText(LENGTH_ERROR)).toBeNull();
    expect(updateDraftSpy).toHaveBeenCalledWith(
      expect.objectContaining({ name, publish: true }),
    );
  });
});

describe("EvalPickerCreateNew — composite mode", () => {
  it("offers composite by default", () => {
    renderWithSource("simulation");
    expect(screen.getByRole("tab", { name: "Composite" })).toBeInTheDocument();
  });

  it("still offers composite when the list is only locked to single evals", () => {
    // The composite builder's child picker locks its list this way and must
    // keep its create options unchanged.
    renderWithSource("simulation", {
      lockedFilters: { template_type: ["single"] },
    });
    expect(screen.getByRole("tab", { name: "Composite" })).toBeInTheDocument();
  });

  it("hides composite when the host asks it to", () => {
    renderWithSource("simulation", { hideCompositeCreate: true });
    expect(screen.queryByRole("tab", { name: "Composite" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Single" })).toBeNull();
    expect(screen.getByText("Eval details")).toBeInTheDocument();
  });
});

describe("EvalPickerCreateNew — working copy prop", () => {
  it.each([
    ["dataset", "dataset"],
    ["task", "tracing"],
    ["tracing", "tracing"],
    ["simulation", "simulation"],
  ])(
    "passes useWorkingCopy=true to %s test mode in single-eval creation",
    (source, captureKey) => {
      capturedProps[captureKey] = null;
      renderWithSource(source);
      expect(capturedProps[captureKey]?.useWorkingCopy).toBe(true);
    },
  );

  it("passes useWorkingCopy=false when creating a composite evaluation", () => {
    capturedProps.simulation = null;
    renderWithSource("simulation");
    fireEvent.click(screen.getByRole("tab", { name: "Composite" }));
    expect(capturedProps.simulation?.useWorkingCopy).toBe(false);
  });
});

describe("EvalPickerCreateNew — simulation source forwarding", () => {
  it("forwards sourceId and sourceColumns to SimulationTestMode so runs without executions keep declared mapping options", () => {
    capturedProps.simulation = null;
    const declaredColumns = [
      {
        field: "call.transcript",
        headerName: "call.transcript",
        dataType: "text",
      },
      {
        field: "call.agent_prompt",
        headerName: "call.agent_prompt",
        dataType: "text",
      },
    ];
    renderWithSource("simulation", {
      sourceId: "run-test-empty-1",
      sourceColumns: declaredColumns,
    });
    expect(capturedProps.simulation?.initialRunTestId).toBe("run-test-empty-1");
    expect(capturedProps.simulation?.sourceColumns).toBe(declaredColumns);
  });
});
