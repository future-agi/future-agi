import React from "react";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import StepperForExperiment from "../StepperForExperiment";
import { useRunExperimentStore } from "../../states";

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: max ? width <= Number(max[1]) : false,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

afterEach(() => {
  cleanup();
  setViewport(1440);
});

describe("New experiment stepper on a phone", () => {
  it("is one compact row where every step keeps its label", () => {
    setViewport(390);
    useRunExperimentStore.setState({ currentStep: 1, visitedSteps: {} });
    render(<StepperForExperiment issues={[]} />);
    const row = screen.getByTestId("experiment-stepper");
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
    expect(
      within(screen.getByTestId("experiment-step-data")).getByText("Data"),
    ).toBeInTheDocument();
    [
      ["configuration", "Setup"],
      ["evaluations", "Evals"],
      ["review", "Review"],
    ].forEach(([id, label]) => {
      const step = screen.getByTestId(`experiment-step-${id}`);
      expect(within(step).getByText(label)).toBeInTheDocument();
      expect(step).toHaveAccessibleName(/./);
    });
  });

  it("shows the same step labels on wide screens", () => {
    setViewport(1440);
    useRunExperimentStore.setState({ currentStep: 1, visitedSteps: {} });
    render(<StepperForExperiment issues={[]} />);
    ["Setup", "Data", "Evals", "Review"].forEach((t) =>
      expect(screen.getByText(t)).toBeInTheDocument(),
    );
  });
});
