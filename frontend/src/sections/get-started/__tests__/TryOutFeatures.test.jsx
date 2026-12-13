/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";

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

    fireEvent.click(screen.getByRole("button", { name: "Start experiment" }));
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
