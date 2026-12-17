// New experiment at 390 px: the name field takes the whole row and
// "+ Description" sits on its own line under it, so the default name is not
// cut off. At 1440 px the button stays beside the name.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { emptyExperimentValues } from "../experimentFormValues";
import ConfigureStepExperimentCreation from "../StepperComponentExperiment/ConfigureStepExperimentCreation";

vi.mock("../StepperComponentExperiment/ConfigureStepLLM", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/ConfigureStepTTS", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/ConfigureStepSTT", () => ({
  default: () => null,
}));
vi.mock("../StartFromExperiment", () => ({ default: () => null }));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    let matches = Boolean(max || min);
    if (max && width > Number(max[1])) matches = false;
    if (min && width < Number(min[1])) matches = false;
    return {
      matches,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    };
  };
};

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  setViewport(1440);
});

function Host() {
  const form = useForm({
    defaultValues: {
      ...emptyExperimentValues(),
      name: "Experiment 25 Nov 2026",
      promptConfig: [],
    },
  });
  return (
    <ConfigureStepExperimentCreation
      control={form.control}
      getValues={form.getValues}
      setValue={form.setValue}
      unregister={form.unregister}
      clearErrors={form.clearErrors}
      watch={form.watch}
      errors={{}}
      nameState={{ onFocus: () => {} }}
    />
  );
}

describe("experiment name row", () => {
  it("puts + Description on its own line at 390 px", () => {
    setViewport(390);
    render(<Host />);
    const row = screen.getByTestId("experiment-name-row");
    expect(
      within(row).getByRole("textbox", { name: /^Experiment name/ }),
    ).toHaveValue("Experiment 25 Nov 2026");
    // Nothing shares the name's row but the field (and its # chip).
    expect(
      within(row).queryByRole("button", { name: "Description" }),
    ).toBeNull();
    const own = screen.getByTestId("experiment-description-row");
    expect(
      within(own).getByRole("button", { name: "Description" }),
    ).toBeVisible();
    expect(own).not.toContainElement(
      screen.getByRole("textbox", { name: /^Experiment name/ }),
    );
  });

  it("keeps + Description beside the name at 1440 px", () => {
    setViewport(1440);
    render(<Host />);
    const row = screen.getByTestId("experiment-name-row");
    expect(
      within(row).getByRole("button", { name: "Description" }),
    ).toBeVisible();
    expect(screen.queryByTestId("experiment-description-row")).toBeNull();
  });
});
