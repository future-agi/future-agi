// New experiment reads the same at 390 px and 1440 px: one set of step
// labels in the stepper. The experiment name's full-name tooltip shows only
// when the field cuts the name off, and below the field, so it never covers
// the stepper above it.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
} from "@testing-library/react";
import { useForm } from "react-hook-form";
import { render } from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { emptyExperimentValues } from "../experimentFormValues";
import ConfigureStepExperimentCreation from "../StepperComponentExperiment/ConfigureStepExperimentCreation";
import StepperForExperiment from "../StepperForExperiment";
import { useRunExperimentStore } from "../../states";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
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

const STEPS = ["configuration", "data", "evaluations", "review"];

const labelsAt = (width) => {
  setViewport(width);
  useRunExperimentStore.setState({ currentStep: 0, visitedSteps: {} });
  render(<StepperForExperiment issues={[]} />);
  const labels = STEPS.map((id) =>
    screen.getByTestId(`experiment-step-${id}`).textContent.trim(),
  );
  cleanup();
  return labels;
};

describe("New experiment stepper", () => {
  it("shows one set of step labels at 1440 px and at 390 px", () => {
    const wide = labelsAt(1440);
    expect(wide).toEqual(["1Setup", "2Data", "3Evals", "4Review"]);
    expect(labelsAt(390)).toEqual(wide);
  });
});

const NAME = "Support replies with the refund policy cited, 25 Nov";

function Host() {
  const form = useForm({
    defaultValues: {
      ...emptyExperimentValues(),
      name: NAME,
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

// The field draws `shown` px of a name `full` px wide.
const sizeInput = (input, full, shown) => {
  Object.defineProperty(input, "scrollWidth", {
    configurable: true,
    get: () => full,
  });
  Object.defineProperty(input, "clientWidth", {
    configurable: true,
    get: () => shown,
  });
};

const wait = (ms) => act(() => new Promise((r) => setTimeout(r, ms)));

describe("experiment name tooltip", () => {
  it.each([1440, 390])(
    "at %i px shows the full name only when the field cuts it off",
    async (width) => {
      setViewport(width);
      render(<Host />);
      const input = screen.getByRole("textbox", { name: /^Experiment name/ });
      const wrap = screen.getByTestId("experiment-name-tip");

      // Cut off: the full name shows on hover.
      sizeInput(input, 600, 240);
      fireEvent.mouseEnter(wrap);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(NAME);
      fireEvent.mouseLeave(wrap);
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());

      // The whole name fits: nothing shows, however long the hover.
      sizeInput(input, 240, 240);
      fireEvent.mouseEnter(wrap);
      fireEvent.mouseOver(input);
      await wait(600);
      expect(screen.queryByRole("tooltip")).toBeNull();
    },
  );
});
