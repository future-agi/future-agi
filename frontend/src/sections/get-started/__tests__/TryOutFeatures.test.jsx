/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, within } from "@testing-library/react";

const mockNavigate = vi.fn();
const mockConsoleEnabled = vi.fn();
const mockStatusOf = vi.fn();

vi.mock("react-router", () => ({
  useNavigate: () => mockNavigate,
}));

vi.mock("src/components/image", () => ({
  default: ({ alt }) => <img alt={alt} />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon" data-icon={icon} />,
}));

vi.mock("src/sections/omega/shell/flags", () => ({
  isOmegaConsoleEnabled: () => mockConsoleEnabled(),
}));

vi.mock("../ModelRoutes", () => ({ default: () => null }));

vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({ statusOf: (p) => mockStatusOf(p) }),
}));

import TryOutFeatures from "../try-out-features/TryOutFeatures";
import { PRODUCT_STATUS } from "src/sections/omega/shell/rollout";

const BASE_BUTTONS = [
  "Create dataset",
  "Choose a dataset",
  "Try evaluations",
  "Open AI Gateway",
];
const OMEGA_BUTTONS = ["Open Console", "Open Sandboxes", "Open Deployments"];
const OMEGA_TITLES = ["Omega Console", "Sandboxes", "Deployments"];

// The action buttons only; "Learn more" is a link, not a button.
const buttonLabels = () =>
  screen.getAllByRole("button").map((button) => button.textContent);

function cardFor(title) {
  let node = screen.getByText(title);
  while (node && !within(node).queryByRole("button")) node = node.parentElement;
  return node;
}

describe("TryOutFeatures", () => {
  beforeEach(() => {
    mockNavigate.mockReset();
    mockConsoleEnabled.mockReset();
    mockStatusOf.mockReset();
  });

  it("renders distinct dataset/experiment cards plus AI Gateway and hides unadmitted Omega cards", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.HIDDEN);

    render(<TryOutFeatures />);

    expect(screen.getByText("Add dataset")).toBeInTheDocument();
    expect(screen.getByText("Experiment")).toBeInTheDocument();
    expect(screen.getByText("Evaluate")).toBeInTheDocument();
    expect(screen.getByText("AI Gateway")).toBeInTheDocument();

    for (const title of OMEGA_TITLES) {
      expect(screen.queryByText(title)).toBeNull();
    }
    expect(buttonLabels()).toEqual(BASE_BUTTONS);

    fireEvent.click(screen.getByRole("button", { name: "Create dataset" }));
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/develop");
  });

  it("labels the Experiment card's button with where it goes (the dataset list)", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.HIDDEN);

    render(<TryOutFeatures />);

    const experiment = cardFor("Experiment");
    const button = within(experiment).getByRole("button");
    expect(button).toHaveTextContent("Choose a dataset");
    expect(
      within(experiment).getByText(/Experiments run on a dataset/),
    ).toBeInTheDocument();

    fireEvent.click(button);
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/develop");
    expect(
      screen.queryByRole("button", { name: /start experiment/i }),
    ).toBeNull();
  });

  it("renders all three Omega cards with their real destinations when every product is admitted", () => {
    mockConsoleEnabled.mockReturnValue(true);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.ADMITTED);

    render(<TryOutFeatures />);

    for (const title of OMEGA_TITLES) {
      expect(screen.getByText(title)).toBeInTheDocument();
    }
    expect(buttonLabels()).toEqual([...BASE_BUTTONS, ...OMEGA_BUTTONS]);

    fireEvent.click(screen.getByRole("button", { name: "Open Console" }));
    expect(mockNavigate).toHaveBeenLastCalledWith("/dashboard/console");
    fireEvent.click(screen.getByRole("button", { name: "Open Sandboxes" }));
    expect(mockNavigate).toHaveBeenLastCalledWith("/dashboard/sandboxes");
    fireEvent.click(screen.getByRole("button", { name: "Open Deployments" }));
    expect(mockNavigate).toHaveBeenLastCalledWith("/dashboard/deployments");
  });

  it("renders only the admitted Omega cards when enabled", () => {
    mockConsoleEnabled.mockReturnValue(true);
    mockStatusOf.mockImplementation((product) =>
      product === "console" || product === "sandboxes"
        ? PRODUCT_STATUS.ADMITTED
        : PRODUCT_STATUS.HIDDEN,
    );

    render(<TryOutFeatures />);

    expect(screen.getByText("Omega Console")).toBeInTheDocument();
    expect(screen.getByText("Sandboxes")).toBeInTheDocument();
    expect(screen.queryByText("Deployments")).toBeNull();
    expect(buttonLabels()).toEqual([
      ...BASE_BUTTONS,
      "Open Console",
      "Open Sandboxes",
    ]);
  });

  it("shows no actionable Omega card for paused products, even with the master switch on", () => {
    mockConsoleEnabled.mockReturnValue(true);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.PAUSED);

    render(<TryOutFeatures />);

    for (const title of OMEGA_TITLES) {
      expect(screen.queryByText(title)).toBeNull();
    }
    expect(buttonLabels()).toEqual(BASE_BUTTONS);
  });

  it("shows no Omega card when the master switch is off, even if the products are admitted", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.ADMITTED);

    render(<TryOutFeatures />);

    for (const title of OMEGA_TITLES) {
      expect(screen.queryByText(title)).toBeNull();
    }
    expect(buttonLabels()).toEqual(BASE_BUTTONS);
  });

  it("hides paused Omega products and shows Console, Sandboxes, and Deployments when all are admitted", () => {
    mockConsoleEnabled.mockReturnValue(true);
    mockStatusOf.mockImplementation((product) =>
      product === "deployments"
        ? PRODUCT_STATUS.PAUSED
        : PRODUCT_STATUS.ADMITTED,
    );

    const { unmount } = render(<TryOutFeatures />);
    expect(screen.getByText("Omega Console")).toBeInTheDocument();
    expect(screen.getByText("Sandboxes")).toBeInTheDocument();
    expect(screen.queryByText("Deployments")).toBeNull();
    unmount();

    mockStatusOf.mockReturnValue(PRODUCT_STATUS.ADMITTED);
    render(<TryOutFeatures />);
    expect(screen.getByText("Omega Console")).toBeInTheDocument();
    expect(screen.getByText("Sandboxes")).toBeInTheDocument();
    expect(screen.getByText("Deployments")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open Deployments" }));
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/deployments");
  });
});
