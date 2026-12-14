/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within, fireEvent } from "@testing-library/react";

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

vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({ statusOf: (p) => mockStatusOf(p) }),
}));

import TryOutFeatures from "../try-out-features/TryOutFeatures";
import { PRODUCT_STATUS } from "src/sections/omega/shell/rollout";

function card(title) {
  const heading = screen.getByText(title, { selector: "*" });
  let node = heading;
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

    expect(screen.queryByText("Omega Console")).toBeNull();
    expect(screen.queryByText("Sandboxes")).toBeNull();
    expect(screen.queryByText("Deployments")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Create dataset" }));
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/develop");

    fireEvent.click(screen.getByRole("button", { name: "Choose a dataset" }));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/develop?tab=experiments",
    );
  });

  it("renders only admitted Omega Console, Sandboxes, and Deployments cards when enabled", () => {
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

    fireEvent.click(screen.getByRole("button", { name: "Open Console" }));
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/console");

    fireEvent.click(screen.getByRole("button", { name: "Open Sandboxes" }));
    expect(mockNavigate).toHaveBeenCalledWith("/dashboard/sandboxes");
  });

  it("labels the Experiment card's button with where it goes (the dataset list)", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.HIDDEN);

    render(<TryOutFeatures />);
    const experiment = card("Experiment");
    const button = within(experiment).getByRole("button");
    expect(button).toHaveTextContent("Choose a dataset");
    expect(
      within(experiment).getByText(/Experiments run on a dataset/),
    ).toBeInTheDocument();
    fireEvent.click(button);
    // The dataset list (DevelopView reads no tab from the address).
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/develop?tab=experiments",
    );
  });

  it("never labels a dataset-list button as starting an experiment", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.HIDDEN);

    render(<TryOutFeatures />);
    const labels = screen.getAllByRole("button").map((b) => b.textContent);
    expect(labels).toEqual([
      "Create dataset",
      "Choose a dataset",
      "Try evaluations",
      "Open AI Gateway",
    ]);
    expect(
      screen.queryByRole("button", { name: /start experiment/i }),
    ).toBeNull();
  });
});
