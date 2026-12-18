import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import TrialReducerSetting from "../StepperComponentExperiment/TrialReducerSetting";
import {
  experimentExtras,
  valuesFromExperiment,
} from "../experimentFormValues";

function SettingsForm({ detail }) {
  const { control, watch } = useForm({
    defaultValues: valuesFromExperiment(detail, { mode: "duplicate" }),
  });
  const values = watch();
  return (
    <>
      <TrialReducerSetting control={control} tries={values.trials} />
      <output data-testid="settings-body">
        {JSON.stringify(experimentExtras(values))}
      </output>
    </>
  );
}
SettingsForm.propTypes = { detail: PropTypes.object.isRequired };

describe("saved run settings in the reducer control", () => {
  it("shows the saved threshold and carries an edited threshold into the body", () => {
    render(
      <SettingsForm
        detail={{
          trials: 3,
          max_concurrency: 2,
          trial_reducer: { kind: "at_least", n: 2 },
          runs: [],
        }}
      />,
    );
    expect(screen.getByRole("combobox")).toHaveTextContent("At least n of 3");
    expect(
      screen.getByRole("spinbutton", { name: "Tries that must pass" }),
    ).toHaveValue(2);
    fireEvent.change(
      screen.getByRole("spinbutton", { name: "Tries that must pass" }),
      {
        target: { value: "3" },
      },
    );
    expect(
      JSON.parse(screen.getByTestId("settings-body").textContent),
    ).toMatchObject({
      trials: 3,
      max_concurrency: 2,
      trial_reducer: { kind: "at_least", n: 3 },
    });
  });

  it("shows Mean after a saved reset rather than a completed run's reducer", () => {
    render(
      <SettingsForm
        detail={{
          trials: 3,
          trial_reducer: null,
          runs: [{ trial_reducer: { kind: "median" } }],
        }}
      />,
    );
    expect(screen.getByRole("combobox")).toHaveTextContent("Mean");
    expect(
      JSON.parse(screen.getByTestId("settings-body").textContent),
    ).not.toHaveProperty("trial_reducer");
  });
});
