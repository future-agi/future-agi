// The answers of an earlier Run prompt can be the baseline of an experiment.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { emptyExperimentValues } from "../../experimentFormValues";
import DataStep from "../DataStep";

vi.mock("../ReadsOnSampleTable", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Experiment/VariableMappingTable", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows", dataset: null, isLoading: false }),
}));
vi.mock("src/sections/develop-detail/Experiment/useVersionScope", () => ({
  useVersionSplitCounts: () => ({}),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/useUnsavedSelection",
  () => ({ useUnsavedSelection: () => ({ sentence: null }) }),
);
vi.mock("src/sections/develop-detail/DataTab/Versions/selectedSample", () => {
  const answer = { id: "answer-id", name: "Answer", origin_type: "others" };
  const modelA = {
    id: "model-a-id",
    name: "Model A",
    origin_type: "run_prompt",
  };
  return {
    useSelectedSampleContext: () => ({
      datasetId: "d1",
      versions: [],
      splits: [],
      exampleCount: 3,
      rowsInScope: 3,
      rows: [],
      sampleRow: null,
      sampleRowLabel: "Row 1",
      setSampleRowId: () => {},
      userColumns: [answer],
      mappingColumns: [answer, modelA],
    }),
  };
});

const evaluator = {
  name: "Embedding similarity",
  config: { mapping: { output: "output", expected: "answer-id" } },
};
let form;
function Host({ defaults, isEditing = false }) {
  form = useForm({
    defaultValues: {
      ...emptyExperimentValues(),
      rowIds: [],
      userEvalMetrics: [evaluator],
      ...defaults,
    },
  });
  return (
    <DataStep
      control={form.control}
      setValue={form.setValue}
      isEditing={isEditing}
    />
  );
}
Host.propTypes = { defaults: PropTypes.object, isEditing: PropTypes.bool };

const title = "Baseline or expected answers column";
const select = () =>
  within(
    screen.getByText(title, { exact: true }).parentElement.parentElement,
  ).getByRole("combobox");

beforeEach(() =>
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    experimentsBasic: true,
  }),
);
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("the baseline column", () => {
  it("offers a Run prompt column and leaves the evaluators' expected column", () => {
    render(<Host defaults={{ columnId: "answer-id" }} />);
    fireEvent.mouseDown(select());
    expect(screen.getByText("Answers from Run prompt")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Model A" }));
    expect(form.getValues("columnId")).toBe("model-a-id");
    expect(form.getValues("userEvalMetrics.0.config.mapping.expected")).toBe(
      "answer-id",
    );
    expect(select()).toHaveTextContent("Model A");
    expect(
      screen.getByText(
        /Results show it under Expected\. Evaluations don't read it as the expected answer/,
      ),
    ).toBeInTheDocument();
  });

  it("shows the name of a Run prompt baseline on Edit", () => {
    render(<Host defaults={{ columnId: "model-a-id" }} isEditing />);
    expect(select()).toHaveTextContent("Model A");
    expect(screen.queryByText("Reference column unavailable")).toBeNull();
  });
});
