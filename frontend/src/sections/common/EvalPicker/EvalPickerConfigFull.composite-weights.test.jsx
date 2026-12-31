/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

import EvalPickerProvider from "./context/EvalPickerProvider";
import { useEvalPickerContext } from "./context/EvalPickerContext";
import EvalPickerConfigFull from "./EvalPickerConfigFull";
import { buildBindingSavePayload } from "./bindingSavePayload";

// A composite binding keeps its own child weights over the template's. The
// edit drawer must show them, or the next save replaces them with defaults.

vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef(({ onReadyChange }, _ref) => {
    React.useEffect(() => {
      onReadyChange?.(true, { output: "col-output" });
    }, [onReadyChange]);
    return <div />;
  });
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});
vi.mock("src/sections/evals/components/ModelSelector", () => ({
  default: () => <div />,
  FAGI_MODEL_VALUES: new Set(["turing_large"]),
}));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

// Hook mocks return referentially stable values.
const { detail, versions, composite, children, idle } = vi.hoisted(() => {
  const children = [
    { child_id: "child-a", child_name: "Accuracy", weight: 0.5 },
    { child_id: "child-b", child_name: "Tone", weight: 0.5 },
  ];
  const shared = {
    template_type: "composite",
    aggregation_enabled: true,
    aggregation_function: "weighted_avg",
  };
  return {
    children,
    detail: {
      data: {
        id: "tpl-1",
        name: "quality",
        owner: "user",
        eval_type: "llm",
        output_type: "percentage",
        config: { required_keys: ["output"] },
        ...shared,
      },
      isLoading: false,
      isError: false,
    },
    versions: { data: undefined, isLoading: true },
    composite: { data: { children, ...shared } },
    idle: { mutate: () => {}, mutateAsync: async () => ({}) },
  };
});
vi.mock("src/sections/evals/hooks/useEvalDetail", () => ({
  useEvalDetail: () => detail,
  useUpdateEval: () => idle,
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => versions,
  useCreateEvalVersion: () => idle,
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCompositeDetail: () => composite,
}));
vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => {
  const inputs = { keys: ["output"] };
  return {
    useCompositeChildrenUnionKeys: () => inputs.keys,
    useCompositeChildrenInputs: () => inputs,
  };
});
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ mode: "oss", isOSS: true, isLoading: false }),
}));

const SAVED = { "child-a": 0.9, "child-b": 0.1 };

// A saved eval as EvaluationDrawer hands it to the picker.
const savedEval = ({ column = null, config = {} }) => ({
  id: "tpl-1",
  templateId: "tpl-1",
  template_type: "composite",
  userEvalId: "binding-1",
  name: "quality",
  mapping: { output: "col-output" },
  run_config: {},
  bindingConfig: {},
  pinned_version_id: "ver-1",
  composite_weight_overrides: column,
  config: { required_keys: ["output"] },
  storedBinding: {
    template_id: "tpl-1",
    name: "quality",
    pinned_version_id: "ver-1",
    error_localizer: false,
    config: { ...config, mapping: { output: "col-output" } },
    composite_weight_overrides: column,
  },
});

// The drawer renders the picker with the provider's own copy of the eval.
const Picker = ({ onSave }) => (
  <EvalPickerConfigFull
    evalData={useEvalPickerContext().selectedEval}
    onBack={() => {}}
    onSave={onSave}
    isSaving={false}
  />
);

let queryClient;
const openEditor = async (evalData) => {
  const onSave = vi.fn();
  const ui = () => (
    <QueryClientProvider client={queryClient}>
      <EvalPickerProvider
        source="experiment"
        sourceId="dataset-1"
        sourceColumns={[{ field: "col-output", headerName: "output" }]}
        onEvalAdded={() => {}}
        onClose={() => {}}
        initialEval={evalData}
      >
        <Picker onSave={onSave} />
      </EvalPickerProvider>
    </QueryClientProvider>
  );
  const view = render(ui());
  // The template's versions, with their own child weights, arrive later.
  versions.data = {
    versions: [
      {
        id: "ver-1",
        version_number: 1,
        is_default: true,
        config_snapshot: { children },
      },
    ],
  };
  versions.isLoading = false;
  view.rerender(ui());
  await screen.findByLabelText("Weight for Accuracy");
  return onSave;
};
const weight = (name) => screen.getByLabelText(`Weight for ${name}`);

describe("EvalPickerConfigFull: a saved composite's child weights", () => {
  beforeEach(() => {
    versions.data = undefined;
    versions.isLoading = true;
    queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
  });
  afterEach(() => {
    cleanup();
    queryClient.clear();
  });

  it.each([
    ["on the binding", { column: SAVED }],
    [
      "only inside its config",
      { config: { composite_weight_overrides: SAVED } },
    ],
  ])("shows the weights saved %s", async (_where, saved) => {
    await openEditor(savedEval(saved));
    expect(weight("Accuracy")).toHaveValue(0.9);
    expect(weight("Tone")).toHaveValue(0.1);
  });

  it("shows the template's weights when none were saved", async () => {
    await openEditor(savedEval({}));
    expect(weight("Accuracy")).toHaveValue(0.5);
    expect(weight("Tone")).toHaveValue(0.5);
  });

  it("keeps the other saved weight when one is edited", async () => {
    const onSave = await openEditor(savedEval({ column: SAVED }));
    fireEvent.change(weight("Accuracy"), { target: { value: "0.7" } });
    fireEvent.blur(weight("Accuracy"));
    const button = screen.getByRole("button", { name: "Update Evaluation" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(
      buildBindingSavePayload(onSave.mock.calls[0][0])
        .composite_weight_overrides,
    ).toEqual({ "child-a": 0.7, "child-b": 0.1 });
  });
});
