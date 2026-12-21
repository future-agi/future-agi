/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";

const mockConsoleEnabled = vi.fn();
const mockStatusOf = vi.fn();

vi.mock("src/sections/omega/shell/flags", () => ({
  isOmegaConsoleEnabled: () => mockConsoleEnabled(),
}));

vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProducts: () => ({ statusOf: (p) => mockStatusOf(p) }),
}));

import OnboardingProfileForm from "../onboarding-profile-form";
import { PRODUCT_STATUS } from "src/sections/omega/shell/rollout";

describe("OnboardingProfileForm goal gating", () => {
  beforeEach(() => {
    mockConsoleEnabled.mockReset();
    mockStatusOf.mockReset();
  });

  it("hides hosted agents & sandboxes goal when workspace is not admitted", () => {
    mockConsoleEnabled.mockReturnValue(false);
    mockStatusOf.mockReturnValue(PRODUCT_STATUS.HIDDEN);

    render(
      <OnboardingProfileForm
        initialData={{ role: "Backend / Platform Engineer", goals: [] }}
        activeStep={1}
        setActiveStep={vi.fn()}
        saveUserData={vi.fn()}
        isSavingUserData={false}
      />,
    );

    expect(
      screen.getByText("Route and Govern AI Gateway Traffic"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Build and Deploy Hosted Agents & Sandboxes"),
    ).toBeNull();
  });

  it("shows hosted agents & sandboxes goal when workspace is admitted to an Omega product", () => {
    mockConsoleEnabled.mockReturnValue(true);
    mockStatusOf.mockImplementation((product) =>
      product === "sandboxes"
        ? PRODUCT_STATUS.ADMITTED
        : PRODUCT_STATUS.HIDDEN,
    );

    render(
      <OnboardingProfileForm
        initialData={{ role: "Backend / Platform Engineer", goals: [] }}
        activeStep={1}
        setActiveStep={vi.fn()}
        saveUserData={vi.fn()}
        isSavingUserData={false}
      />,
    );

    expect(
      screen.getByText("Build and Deploy Hosted Agents & Sandboxes"),
    ).toBeInTheDocument();
  });
});
