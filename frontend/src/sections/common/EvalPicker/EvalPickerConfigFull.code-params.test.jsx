/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render as renderWithTheme } from "src/utils/test-utils";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import EvalPickerProvider from "./context/EvalPickerProvider";
import EvalPickerConfigFull from "./EvalPickerConfigFull";

// In the customer's own code an input can have a default (`reference=""`).
// Such an input is one fixed value for every row or is mapped to a column.
// A saved column stays until the person chooses a fixed value.

const { captured, detail, idle, stable } = vi.hoisted(() => ({
  captured: { variables: [], codeParams: null },
  detail: { data: null, isLoading: false, isError: false },
  idle: { mutate: () => {}, mutateAsync: async () => ({}) },
  // Hook answers that stay the same object on every render.
  stable: {
    versions: { data: { versions: [] } },
    composite: { data: null },
    keys: [],
    childrenLoading: false,
  },
}));

// Like the real panel: it drops the saved keys its variables leave out and is
// ready once every variable has a column.
vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    const { variables, initialMapping, onReadyChange } = props;
    captured.variables.push(variables);
    captured.codeParams = props.codeParams;
    const [mapping, setMapping] = React.useState({ ...initialMapping });
    React.useEffect(() => {
      if (!variables.length) return;
      setMapping((prev) => {
        const kept = Object.entries(prev).filter(([k]) =>
          variables.includes(k),
        );
        return kept.length === Object.keys(prev).length
          ? prev
          : Object.fromEntries(kept);
      });
    }, [variables]);
    const ready = variables.every((v) => mapping[v]);
    React.useEffect(() => {
      onReadyChange?.(ready, mapping);
    }, [ready, mapping, onReadyChange]);
    return (
      <div>
        {variables.map((v) => (
          <button
            key={v}
            type="button"
            onClick={() => setMapping((prev) => ({ ...prev, [v]: `col-${v}` }))}
          >
            {`row ${v}`}
          </button>
        ))}
      </div>
    );
  });
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});

vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TracingTestModeMock";
  return { default: M };
});
vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});
vi.mock("src/sections/evals/components/CreateSimulationPreviewMode", () => {
  const M = React.forwardRef(() => <div />);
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
vi.mock("src/sections/common/DecisionJudges/DecisionQuestionEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/FewShotExamples", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/tasks/components/TaskFilterBar", () => ({
  default: () => <div />,
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/sections/evals/components/EvalResultDisplay", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => detail,
  useUpdateEval: () => idle,
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => stable.versions,
  useCreateEvalVersion: () => idle,
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCompositeDetail: () => stable.composite,
}));
vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => stable.keys,
  useCompositeChildrenInputs: () => ({
    keys: stable.keys,
    isLoading: stable.childrenLoading,
  }),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    mode: "oss",
    isCloud: false,
    isOSS: true,
    isEE: false,
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

let queryClient;
beforeEach(() => {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  captured.variables = [];
  captured.codeParams = null;
  stable.composite = { data: null };
  stable.keys = [];
  stable.childrenLoading = false;
});
afterEach(() => {
  cleanup();
  queryClient.clear();
});

// As v1.68.0 stored the customer's own code: without a parameter schema.
const useEvaluator = (code, { owner = "user", ...config } = {}) => {
  detail.data = {
    id: "tpl-1",
    name: "own_scorer",
    owner,
    eval_type: "code",
    output_type: "percentage",
    current_version: "V1",
    config: { code, language: "python", required_keys: [], ...config },
  };
};

const SAVED = {
  id: "tpl-1",
  templateId: "tpl-1",
  userEvalId: "binding-1",
  name: "own_scorer",
};

const renderPicker = ({ source = "dataset", evalData, isEdit = true }) => {
  const onSave = vi.fn();
  renderWithTheme(
    <QueryClientProvider client={queryClient}>
      <EvalPickerProvider
        source={source}
        sourceId="dataset-1"
        sourceColumns={[{ field: "col-output", headerName: "output" }]}
        existingEvals={[]}
        onEvalAdded={() => {}}
        onClose={() => {}}
        initialEval={isEdit ? evalData : null}
      >
        <EvalPickerConfigFull
          evalData={evalData}
          onBack={() => {}}
          onSave={onSave}
          isSaving={false}
        />
      </EvalPickerProvider>
    </QueryClientProvider>,
  );
  return onSave;
};

const save = async (name, onSave) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
  return onSave.mock.calls[0][0];
};

const CODE = 'def evaluate(output, reference="", threshold=0.5):\n    return 1';
const MAPPING = {
  output: "col-output",
  reference: "col-reference",
  threshold: "col-threshold",
};

describe("EvalPickerConfigFull — a saved evaluation whose inputs have defaults", () => {
  beforeEach(() => useEvaluator(CODE));

  // The code loads after the workbench panel opens, so its first list of
  // variables counts as well.
  it.each(["dataset", "experiment", "run-optimization", "workbench"])(
    "keeps every saved column as a row in the %s drawer",
    async (source) => {
      renderPicker({ source, evalData: { ...SAVED, mapping: MAPPING } });

      await screen.findByRole("button", { name: "row output" });
      expect(captured.variables.length).toBeGreaterThan(0);
      for (const variables of captured.variables) {
        expect([...variables].sort()).toEqual(Object.keys(MAPPING).sort());
      }
      // Their values come from the columns, not from the parameters.
      expect(captured.codeParams).toEqual({});
    },
  );

  it("is unchanged when it is only opened", async () => {
    renderPicker({ evalData: { ...SAVED, mapping: MAPPING } });

    await screen.findByRole("button", { name: "row reference" });
    expect(
      screen.getByRole("button", { name: "Update Evaluation" }),
    ).toBeDisabled();
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });

  it("keeps the columns when only the name changes", async () => {
    const onSave = renderPicker({ evalData: { ...SAVED, mapping: MAPPING } });
    await screen.findByRole("button", { name: "row reference" });

    fireEvent.change(
      screen.getByPlaceholderText("e.g. toxicity-check, my-custom-eval"),
      { target: { value: "renamed_scorer" } },
    );
    const { bindingPayload } = await save("Update Evaluation", onSave);

    expect(bindingPayload.name).toBe("renamed_scorer");
    expect(bindingPayload.config.mapping).toEqual(MAPPING);
  });

  it("drops a column only when the person chooses a fixed value", async () => {
    const onSave = renderPicker({ evalData: { ...SAVED, mapping: MAPPING } });

    fireEvent.click(
      await screen.findByRole("button", {
        name: "Use a fixed value for threshold",
      }),
    );
    fireEvent.change(await screen.findByLabelText("threshold"), {
      target: { value: "0.7" },
    });
    const { bindingPayload } = await save("Update Evaluation", onSave);

    expect(bindingPayload.config.mapping).toEqual({
      output: "col-output",
      reference: "col-reference",
    });
    expect(bindingPayload.config.params).toEqual({ threshold: 0.7 });
  });

  it("drops the last column too when its input gets a fixed value", async () => {
    useEvaluator("def evaluate(threshold=0.5):\n    return 1");
    const onSave = renderPicker({
      evalData: { ...SAVED, mapping: { threshold: "col-threshold" } },
    });

    fireEvent.click(
      await screen.findByRole("button", {
        name: "Use a fixed value for threshold",
      }),
    );
    const { bindingPayload } = await save("Update Evaluation", onSave);

    expect(bindingPayload.config.mapping).toEqual({});
    expect(bindingPayload.config.params).toEqual({ threshold: 0.5 });
  });
});

describe("EvalPickerConfigFull — adding an evaluator whose inputs have defaults", () => {
  const add = { id: "tpl-1", templateId: "tpl-1", name: "own_scorer" };

  it("adds with the defaults shown when nothing is mapped", async () => {
    useEvaluator('def evaluate(output, mode="strict", threshold=0.5):\n  pass');
    const onSave = renderPicker({ evalData: add, isEdit: false });

    fireEvent.click(await screen.findByRole("button", { name: "row output" }));
    const saved = await save("Add Evaluation", onSave);

    expect(saved.mapping).toEqual({ output: "col-output" });
    expect(saved.params).toEqual({ mode: "strict", threshold: 0.5 });
  });

  it("maps an input with a default to a column", async () => {
    useEvaluator(CODE);
    const onSave = renderPicker({ evalData: add, isEdit: false });

    fireEvent.click(await screen.findByRole("button", { name: "row output" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Map reference instead" }),
    );
    // A chosen row needs a column like every other row.
    expect(
      screen.getByRole("button", { name: "Add Evaluation" }),
    ).toBeDisabled();
    fireEvent.click(
      await screen.findByRole("button", { name: "row reference" }),
    );
    const saved = await save("Add Evaluation", onSave);

    expect(saved.mapping).toEqual({
      output: "col-output",
      reference: "col-reference",
    });
    expect(saved.params).toEqual({ threshold: 0.5 });
  });

  it("leaves the defaults to the server when the evaluator stores them", async () => {
    useEvaluator(CODE, {
      function_params_schema: {
        reference: { type: "string", default: "" },
        threshold: { type: "number", default: 0.5 },
      },
    });
    const onSave = renderPicker({ evalData: add, isEdit: false });

    fireEvent.click(await screen.findByRole("button", { name: "row output" }));
    const saved = await save("Add Evaluation", onSave);

    expect(saved.params).toEqual({});
  });

  it("offers no mapping for a built-in evaluator's parameters", async () => {
    useEvaluator("def evaluate(input, output, expected, context, **kwargs):", {
      owner: "system",
      required_keys: ["output"],
      function_params_schema: { min_words: { type: "integer", default: 1 } },
    });
    renderPicker({ evalData: add, isEdit: false });

    expect(await screen.findByLabelText("min_words")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /instead$/ })).toBeNull();
  });
});

describe("EvalPickerConfigFull — a composite with a Code child", () => {
  // The composite's own answer lists only what its children declare, and a
  // user's Code child declares nothing.
  const setComposite = () => {
    detail.data = {
      id: "tpl-1",
      name: "quality",
      owner: "user",
      template_type: "composite",
      eval_type: "llm",
      output_type: "percentage",
      config: {},
    };
    stable.composite = {
      data: {
        aggregation_enabled: true,
        aggregation_function: "weighted_avg",
        children: [
          { child_id: "llm", child_name: "Tone", required_keys: ["output"] },
          { child_id: "code", child_name: "Match", required_keys: [] },
        ],
      },
    };
    stable.keys = ["output", "input", "expected"];
  };
  const composite = {
    id: "tpl-1",
    templateId: "tpl-1",
    name: "quality",
    template_type: "composite",
  };

  it("maps the Code child's inputs to dataset columns before it can be added", async () => {
    setComposite();
    const onSave = renderPicker({ evalData: composite, isEdit: false });

    fireEvent.click(await screen.findByRole("button", { name: "row output" }));
    expect(
      screen.getByRole("button", { name: "Add Evaluation" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "row input" }));
    fireEvent.click(screen.getByRole("button", { name: "row expected" }));
    const saved = await save("Add Evaluation", onSave);

    expect(saved.mapping).toEqual({
      output: "col-output",
      input: "col-input",
      expected: "col-expected",
    });
  });

  it("keeps every saved key, and holds Add, while a child is still loading", async () => {
    setComposite();
    stable.keys = ["output"];
    stable.childrenLoading = true;
    const mapping = {
      output: "col-output",
      input: "col-input",
      expected: "col-expected",
    };
    renderPicker({ evalData: { ...composite, mapping }, isEdit: false });

    await screen.findByRole("button", { name: "row expected" });
    // Every row has its column, yet the children's inputs are not all known.
    expect(
      screen.getByRole("button", { name: "Add Evaluation" }),
    ).toBeDisabled();
    captured.variables
      .filter((variables) => variables.length)
      .forEach((variables) =>
        expect(variables).toEqual(["output", "input", "expected"]),
      );
  });
});
