/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render } from "src/utils/test-utils";
import { screen, fireEvent, act, waitFor } from "@testing-library/react";

import EvalPickerProvider from "./context/EvalPickerProvider";
import EvalPickerCreateNew from "./EvalPickerCreateNew";

// A new code evaluation whose input has a default (`reference=""`): the input
// is one fixed value for every row, or is mapped to a column.

const { capturedProps } = vi.hoisted(() => ({
  capturedProps: { dataset: null },
}));

vi.mock("src/sections/evals/components/DatasetTestMode", () => {
  const M = React.forwardRef((props, _ref) => {
    capturedProps.dataset = props;
    return <div />;
  });
  M.displayName = "DatasetTestModeMock";
  return { default: M, JsonValueTree: () => <div /> };
});
vi.mock("src/sections/evals/components/SimulationTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "SimulationTestModeMock";
  return { default: M };
});
vi.mock("src/sections/evals/components/TracingTestMode", () => {
  const M = React.forwardRef(() => <div />);
  M.displayName = "TracingTestModeMock";
  return { default: M };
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
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/LLMPromptEditor", () => ({
  default: () => <div />,
}));
vi.mock("src/sections/evals/components/CodeEvalEditor", () => ({
  default: ({ code, setCode }) => (
    <textarea
      aria-label="Code"
      value={code}
      onChange={(e) => setCode(e.target.value)}
    />
  ),
}));
vi.mock("src/sections/evals/components/OutputTypeConfig", () => ({
  default: () => <div />,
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
vi.mock(
  "src/sections/tasks/components/TaskLivePreview",
  async (importOriginal) => {
    const actual = await importOriginal();
    return { buildApiFilterArray: actual.buildApiFilterArray };
  },
);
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
    mutateAsync: vi.fn(async () => ({})),
  }),
}));
vi.mock("src/sections/evals/hooks/useCompositeEval", () => ({
  useCreateCompositeEval: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("src/sections/evals/hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenUnionKeys: () => [],
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useFeatureLocked: () => ({ locked: false, isLoading: false }),
  useFeatureDenied: () => false,
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false, isCloud: true }),
}));

const openCode = async () => {
  const onSave = vi.fn();
  render(
    <EvalPickerProvider
      source="dataset"
      sourceId="dataset-1"
      sourceColumns={[]}
      existingEvals={[]}
      onEvalAdded={() => {}}
      onClose={() => {}}
    >
      <EvalPickerCreateNew onBack={() => {}} onSave={onSave} />
    </EvalPickerProvider>,
  );
  fireEvent.click(screen.getByRole("tab", { name: "Code" }));
  fireEvent.change(await screen.findByLabelText("Code"), {
    target: {
      value:
        'def evaluate(output, reference="", threshold=0.5):\n    return 1\n',
    },
  });
  fireEvent.change(screen.getByPlaceholderText("e.g. hallucination_detector"), {
    target: { value: "my_code_eval" },
  });
  await waitFor(() =>
    expect(capturedProps.dataset.variables).toEqual(["output"]),
  );
  return onSave;
};

const saveWith = async (mapping, onSave) => {
  await act(async () => capturedProps.dataset.onReadyChange(true, mapping));
  await act(async () => {
    fireEvent.click(
      screen.getByRole("button", { name: "Save & Add Evaluation" }),
    );
  });
  await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
  return onSave.mock.calls[0][0];
};

describe("EvalPickerCreateNew — an input with a default", () => {
  beforeEach(() => {
    capturedProps.dataset = null;
  });

  it("can be mapped to a column", async () => {
    const onSave = await openCode();
    fireEvent.change(screen.getByLabelText("threshold"), {
      target: { value: "0.7" },
    });

    fireEvent.click(
      screen.getByRole("button", { name: "Map reference instead" }),
    );
    expect(capturedProps.dataset.variables).toEqual(["output", "reference"]);
    const saved = await saveWith(
      { output: "col-1", reference: "col-2" },
      onSave,
    );

    expect(saved.mapping).toEqual({ output: "col-1", reference: "col-2" });
    expect(saved.params).toEqual({ threshold: 0.7 });
  });

  it("goes back to a fixed value and leaves the mapping", async () => {
    const onSave = await openCode();
    fireEvent.click(
      screen.getByRole("button", { name: "Map threshold instead" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Use a fixed value for threshold" }),
    );
    fireEvent.change(screen.getByLabelText("threshold"), {
      target: { value: "0.7" },
    });

    expect(capturedProps.dataset.variables).toEqual(["output"]);
    // Not every panel forgets the column of a row that went away.
    const saved = await saveWith(
      { output: "col-1", threshold: "col-3" },
      onSave,
    );

    expect(saved.mapping).toEqual({ output: "col-1" });
    expect(saved.params).toEqual({ threshold: 0.7 });
  });
});
