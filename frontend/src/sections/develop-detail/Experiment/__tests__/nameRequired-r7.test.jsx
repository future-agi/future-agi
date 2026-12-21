import React from "react";
import { useForm } from "react-hook-form";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import PropTypes from "prop-types";
import { afterEach, describe, expect, it, vi } from "vitest";
import ConfigureStepExperimentCreation from "../StepperComponentExperiment/ConfigureStepExperimentCreation";
import { ExperimentFormContext } from "../ExperimentFormContext";

vi.mock("../StepperComponentExperiment/ConfigureStepLLM", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/ConfigureStepSTT", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/ConfigureStepTTS", () => ({
  default: () => null,
}));
vi.mock("../StartFromExperiment", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(cleanup);

const ctx = {
  datasetId: null,
  datasetName: "support-faq",
  isEditing: false,
  nextOrdinal: null,
  columns: [],
  mappingColumns: [],
  jsonSchemas: {},
  rows: [],
  versions: [],
  splits: [],
};

function Harness({ nameState }) {
  const form = useForm({
    defaultValues: { name: "Support FAQ · 24 Nov", promptConfig: [] },
  });
  return (
    <ThemeProvider theme={createTheme()}>
      <ExperimentFormContext.Provider value={ctx}>
        <ConfigureStepExperimentCreation
          control={form.control}
          setValue={form.setValue}
          getValues={form.getValues}
          watch={form.watch}
          unregister={form.unregister}
          clearErrors={form.clearErrors}
          setError={form.setError}
          errors={{}}
          allColumns={[]}
          nameState={nameState}
          handleModelTypeChange={() => {}}
        />
      </ExperimentFormContext.Provider>
    </ThemeProvider>
  );
}
Harness.propTypes = { nameState: PropTypes.object };

describe("Experiment name required marker", () => {
  it("is shown while the name is a suggestion", () => {
    render(<Harness nameState={{ suggested: true }} />);
    expect(
      screen.getByRole("textbox", { name: /Experiment name/ }),
    ).toBeRequired();
  });
  it("is shown while the name is one the user typed", () => {
    render(<Harness nameState={{ suggested: false }} />);
    expect(
      screen.getByRole("textbox", { name: /Experiment name/ }),
    ).toBeRequired();
  });
});
