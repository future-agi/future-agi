/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import EvalPickerProvider from "../context/EvalPickerProvider";
import { useEvalPickerContext } from "../context/EvalPickerContext";
import EvalPickerConfigFull from "../EvalPickerConfigFull";
import { serializeEvalConfig } from "../serializeEvalConfig";
import { DEFAULT_VERSION_RUNS_LINE } from "../versionPickHosts";
import { initialEvalFromRow, serializeEvalEdit } from "../savedSimulationEval";
import { normalizeEvalPickerEval } from "../evalPickerValue";

vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    const { onReadyChange } = props;
    React.useEffect(() => {
      onReadyChange?.(true, { output: "col-output" });
    }, [onReadyChange]);
    return <div />;
  });
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});

vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    const { onReadyChange } = props;
    React.useEffect(() => {
      onReadyChange?.(true, { output: "span.output" });
    }, [onReadyChange]);
    return <div />;
  });
  M.displayName = "TracingTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    const { onReadyChange } = props;
    React.useEffect(() => {
      onReadyChange?.(true, { output: "sim.output" });
    }, [onReadyChange]);
    return <div />;
  });
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/CreateSimulationPreviewMode", () => {
  const M = React.forwardRef((props, _ref) => {
    const { onReadyChange } = props;
    React.useEffect(() => {
      onReadyChange?.(true, { output: "sim.output" });
    }, [onReadyChange]);
    return <div />;
  });
  M.displayName = "CreateSimulationPreviewModeMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/TestPlayground", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TestPlaygroundMock";
  return { default: M };
});

vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => <div />,
  FAGI_MODEL_VALUES: new Set(["turing_large", "turing_small", "turing_flash"]),
}));

vi.mock("src/sections/evals/components/InstructionEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/common/DecisionJudges/DecisionQuestionEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: ({ passThreshold, onPassThresholdChange }) => (
    <input
      aria-label="Pass threshold"
      value={passThreshold}
      onChange={(e) => onPassThresholdChange(Number(e.target.value))}
    />
  ),
}));

vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: () => <div />,
}));

vi.mock("src/sections/tasks/components/TaskLivePreview", () => ({
  buildApiFilterArray: () => [],
}));

vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div />,
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: {
    TURING_MODELS: "turing_models",
    AGENTIC_EVAL: "agentic_eval",
    JEV_MODELS: "jev_models",
  },
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
}));

vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isLoading: false, isSelfHosted: false }),
}));

vi.mock("src/hooks/useErrorLocalization", () => ({
  useErrorLocalizationAvailable: () => false,
}));

const { detail, versions } = vi.hoisted(() => ({
  detail: {
    data: {
      id: "tpl-v-1",
      name: "groundedness_judge",
      eval_type: "llm",
      owner: "user",
      pass_threshold: 0.6,
      current_version: 2,
      config: {
        model: "gpt-4.1-mini",
        rule_prompt: "Check groundedness for {{output}}",
        output: "pass_fail",
        required_keys: ["output"],
      },
    },
  },
  versions: {
    data: {
      versions: [
        {
          id: "ver-2",
          version_number: 2,
          is_default: true,
          model: "gpt-4.1-mini",
          config_snapshot: {
            model: "gpt-4.1-mini",
            rule_prompt: "Check groundedness v2 for {{output}}",
            output: "pass_fail",
            required_keys: ["output"],
          },
        },
        {
          id: "ver-1",
          version_number: 1,
          is_default: false,
          model: "gpt-4o-mini",
          config_snapshot: {
            model: "gpt-4o-mini",
            rule_prompt: "Check groundedness v1 for {{output}}",
            output: "pass_fail",
            required_keys: ["output"],
          },
        },
      ],
    },
  },
}));

vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => ({
    data: detail.data,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useUpdateEval: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({
    data: versions.data,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useCreateEvalVersion: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

const { composite, childInputs } = vi.hoisted(() => ({
  composite: {
    single: {},
    loaded: {
      data: {
        aggregation_enabled: true,
        aggregation_function: "avg",
        children: [
          { child_id: "child-1", child_name: "Tone", eval_type: "llm" },
        ],
      },
      isPending: false,
      isFetching: false,
      isError: false,
    },
  },
  childInputs: {
    keys: ["output"],
    required: ["output"],
    unknown: false,
    hasData: true,
    isLoading: false,
    isError: false,
    retry: () => {},
  },
}));

vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCompositeDetail: (_id, enabled) =>
    enabled ? composite.loaded : composite.single,
}));

vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenInputs: () => childInputs,
}));

function renderPicker({
  source = "dataset",
  evalData = {},
  onSave = vi.fn(),
} = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const mergedEval = {
    id: "tpl-v-1",
    templateId: "tpl-v-1",
    name: "groundedness_judge",
    eval_type: "llm",
    owner: "user",
    ...evalData,
  };
  return {
    onSave,
    ...render(
      <QueryClientProvider client={client}>
        <EvalPickerProvider
          source={source}
          sourceId="src-1"
          sourceRowType="traces"
          sourceColumns={[{ id: "col-output", name: "output" }]}
          existingEvals={[]}
          onEvalAdded={vi.fn()}
          onClose={vi.fn()}
          initialEval={evalData.userEvalId ? mergedEval : null}
        >
          <EvalPickerConfigFull
            evalData={mergedEval}
            onBack={vi.fn()}
            onSave={onSave}
            isSaving={false}
          />
        </EvalPickerProvider>
      </QueryClientProvider>,
    ),
  };
}

beforeEach(() => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    experimentsBasic: true,
    madeReal: ["dataset.evalVersions", "evals.editorHeader"],
  });
});

afterEach(() => {
  setLaunchOverrideForTest(null);
});

describe("EvalPickerConfigFull saved-version selector & pin clarity (E735-5)", () => {
  it.each(["dataset", "task", "simulation", "create-simulate", "experiment"])(
    "renders an interactive Saved eval version selector, pin clarity badge, and saves chosen version on %s host",
    async (source) => {
      const { onSave } = renderPicker({ source });

      const selector = await screen.findByRole("combobox", {
        name: "Saved eval version",
      });
      expect(selector).toBeInTheDocument();
      expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
        /Auto · Default \(V2\)/,
      );

      fireEvent.mouseDown(selector);
      const listbox = await screen.findByRole("listbox");
      fireEvent.click(within(listbox).getByRole("option", { name: /^V1\b/ }));

      await waitFor(() => {
        expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
          /Pinned · V1/,
        );
      });

      const addBtn = screen.getByRole("button", { name: /Add Evaluation/i });
      await waitFor(() => expect(addBtn).toBeEnabled());
      fireEvent.click(addBtn);

      await waitFor(() => {
        expect(onSave).toHaveBeenCalled();
      });
      const selection = onSave.mock.calls[0][0];
      expect(selection.versionId).toBe("ver-1");
      expect(selection.pinned_version_id).toBe("ver-1");
      expect(selection.config.version_pin).toBe("v1");

      if (["simulation", "create-simulate"].includes(source)) {
        const serialized = serializeEvalConfig(selection);
        expect(serialized.config.version_pin).toBe("v1");
        expect(serialized.config.run_config.version_pin).toBe("v1");
        expect(serialized.config.run_config.pinned_version_id).toBe("ver-1");
      }
    },
  );

  it("adds the evaluator to a task on its default version when none is chosen", async () => {
    const { onSave } = renderPicker({ source: "task" });

    const addBtn = await screen.findByRole("button", {
      name: /Add Evaluation/i,
    });
    await waitFor(() => expect(addBtn).toBeEnabled());
    fireEvent.click(addBtn);

    await waitFor(() => expect(onSave).toHaveBeenCalled());
    const selection = onSave.mock.calls[0][0];
    expect(selection).not.toHaveProperty("pinned_version_id");
    expect(serializeEvalConfig(selection).config.run_config.model).toBe(
      "gpt-4.1-mini",
    );
  });

  // Each child of a composite runs its own version on a task.
  it("offers no version of a composite evaluation on a task", async () => {
    const single = detail.data;
    detail.data = { ...single, template_type: "composite" };
    try {
      renderPicker({ source: "task" });
      expect(
        await screen.findByText(DEFAULT_VERSION_RUNS_LINE),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("combobox", { name: "Saved eval version" }),
      ).toBeNull();
    } finally {
      detail.data = single;
    }
  });

  // A task hands the version its server stored; the settings of an earlier
  // release can still name another one, which no run of that task reads.
  it.each([
    ["ver-1", /Pinned · V1/],
    [null, /Auto · Default \(V2\)/],
  ])(
    "reopens a task's evaluator on the stored version %s",
    async (stored, status) => {
      renderPicker({
        source: "task",
        evalData: {
          userEvalId: "binding-9",
          pinned_version_id: stored,
          config: {
            run_config: { version_pin: "v1", pinned_version_id: "ver-1" },
          },
        },
      });
      await waitFor(() =>
        expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
          status,
        ),
      );
    },
  );

  // On New task an evaluator can be edited before the task has run anything.
  it("says nothing of earlier results where the host has none", async () => {
    renderPicker({
      source: "task",
      evalData: { userEvalId: "binding-9", pinned_version_id: null },
    });
    fireEvent.mouseDown(
      await screen.findByRole("combobox", { name: "Saved eval version" }),
    );
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(within(listbox).getByRole("option", { name: /^V1\b/ }));
    await waitFor(() =>
      expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
        /Pinned · V1/,
      ),
    );
    expect(screen.queryByText(/billed again/)).toBeNull();
  });

  it("shows explicit Pinned status when reopening a simulation binding pinned to V1 and switches back to Auto on Default", async () => {
    renderPicker({
      source: "simulation",
      evalData: {
        userEvalId: "binding-9",
        config: { run_config: { version_pin: "v1", pinned_version_id: "ver-1" } },
      },
    });

    const selector = await screen.findByRole("combobox", {
      name: "Saved eval version",
    });
    await waitFor(() => {
      expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
        /Pinned · V1/,
      );
    });

    fireEvent.mouseDown(selector);
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(
      within(listbox).getByRole("option", { name: /Default version/i }),
    );

    await waitFor(() => {
      expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
        /Auto · Default \(V2\)/,
      );
    });
  });
});

describe("a saved simulation eval's version", () => {
  const V1_PIN = {
    version_pin: "v1",
    run_config: { version_pin: "v1", pinned_version_id: "ver-1" },
  };
  const LATEST_PIN = {
    version_pin: "latest",
    run_config: { version_pin: "latest", pinned_version_id: "ver-2" },
  };
  const ID_PIN = { run_config: { pinned_version_id: "ver-1" } };
  const loadedVersions = versions.data;

  afterEach(() => {
    versions.data = loadedVersions;
  });

  const reopen = (config) => {
    const row = {
      id: "cfg-1",
      name: "groundedness",
      template_id: "tpl-v-1",
      mapping: { output: "old.path" },
      config,
    };
    return {
      row,
      ...renderPicker({
        source: "simulation",
        evalData: normalizeEvalPickerEval(initialEvalFromRow(row)),
      }),
    };
  };
  const expectStatus = (status) =>
    waitFor(() =>
      expect(screen.getByTestId("eval-picker-pin-status")).toHaveTextContent(
        status,
      ),
    );
  const saveEdit = async ({ onSave, row }) => {
    const update = await screen.findByRole("button", {
      name: /Update Evaluation/i,
    });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    return serializeEvalEdit(onSave.mock.calls[0][0], row);
  };

  it.each([
    ["a numbered version", V1_PIN, /Pinned · V1/],
    ["a label saved beside the settings", { version_pin: "v1" }, /Pinned · V1/],
    ["the latest version", LATEST_PIN, /Pinned · Latest/],
    ["a version id", ID_PIN, /Pinned · V1/],
  ])("reopens on %s", async (_case, config, status) => {
    reopen(config);
    await expectStatus(status);
  });

  it.each([
    ["a numbered version", V1_PIN, /Pinned · V1/],
    ["the latest version", LATEST_PIN, /Pinned · Latest/],
    ["a version id", ID_PIN, /Pinned · V1/],
  ])("keeps %s on a mapping edit", async (_case, config, status) => {
    const view = reopen(config);
    await expectStatus(status);

    const saved = await saveEdit(view);
    expect(saved.mapping).toEqual({ output: "sim.output" });
    expect(saved.config).toMatchObject(config);
    expect(saved.config).not.toHaveProperty("pass_threshold");
    expect(saved.config.run_config).not.toHaveProperty("pass_threshold");
  });

  it("clears it when Default version is chosen, and reopens on the default", async () => {
    const view = reopen(V1_PIN);
    await expectStatus(/Pinned · V1/);
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Saved eval version" }),
    );
    fireEvent.click(
      within(await screen.findByRole("listbox")).getByRole("option", {
        name: /Default version/i,
      }),
    );

    const { config } = await saveEdit(view);
    expect(view.onSave.mock.calls[0][0].pass_threshold).toBe(0.6);
    expect(config).toMatchObject({
      version_pin: null,
      run_config: { version_pin: null, pinned_version_id: null },
    });
    expect(config).not.toHaveProperty("pass_threshold");
    expect(config.run_config).not.toHaveProperty("pass_threshold");

    view.unmount();
    reopen(config);
    await expectStatus(/Auto · Default \(V2\)/);
  });

  it.each([
    [
      "its version no longer exists",
      {
        version_pin: "v9",
        run_config: { version_pin: "v9", pinned_version_id: "ver-9" },
      },
      loadedVersions,
    ],
    [
      "its version id no longer exists",
      { run_config: { pinned_version_id: "ver-9" } },
      loadedVersions,
    ],
    ["the versions have not loaded", V1_PIN, undefined],
    ["the latest version has not loaded", LATEST_PIN, undefined],
  ])("is not cleared by a save when %s", async (_case, config, loaded) => {
    versions.data = loaded;
    const saved = await saveEdit(reopen(config));

    expect(saved.mapping).toEqual({ output: "sim.output" });
    expect(saved.config).not.toHaveProperty("version_pin");
    expect(saved.config.run_config).not.toHaveProperty("version_pin");
    expect(saved.config.run_config).not.toHaveProperty("pinned_version_id");
  });
});

describe("a saved simulation eval's threshold, with no version pinned", () => {
  const SelectedEvalConfig = ({ onSave }) => {
    const { selectedEval } = useEvalPickerContext();
    return (
      <EvalPickerConfigFull
        evalData={selectedEval}
        onBack={vi.fn()}
        onSave={onSave}
        isSaving={false}
      />
    );
  };

  it.each([
    ["keeps a saved 0.8", 0.8, null, 0.8],
    ["keeps a saved 0", 0, null, 0],
    ["keeps a saved 1", 1, null, 1],
    ["saves a changed value", 0.8, "0.3", 0.3],
  ])("%s", async (_case, saved, typed, expected) => {
    const onSave = vi.fn();
    const row = {
      id: "cfg-1",
      name: "groundedness",
      template_id: "tpl-v-1",
      mapping: { output: "old.path" },
      config: {
        required: true,
        pass_threshold: saved,
        run_config: { data_injection: { call_context: true } },
      },
    };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <EvalPickerProvider
          source="simulation"
          sourceId="src-1"
          initialEval={initialEvalFromRow(row)}
        >
          <SelectedEvalConfig onSave={onSave} />
        </EvalPickerProvider>
      </QueryClientProvider>,
    );

    const threshold = await screen.findByLabelText("Pass threshold");
    await waitFor(() => expect(threshold).toHaveValue(String(saved)));
    if (typed) fireEvent.change(threshold, { target: { value: typed } });
    const update = screen.getByRole("button", { name: /Update Evaluation/i });
    await waitFor(() => expect(update).toBeEnabled());
    fireEvent.click(update);
    await waitFor(() => expect(onSave).toHaveBeenCalled());

    const { config } = serializeEvalEdit(onSave.mock.calls[0][0], row);
    expect(config.pass_threshold).toBe(expected);
    expect(config.run_config.pass_threshold).toBe(expected);
  });
});
