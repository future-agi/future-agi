import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import FeatureUnavailable from "../FeatureUnavailable";

const theme = createTheme();

function renderWithTheme(ui) {
  return render(<ThemeProvider theme={theme}>{ui}</ThemeProvider>);
}

describe("FeatureUnavailable", () => {
  it("shows owner setup guidance and action without telling owners to ask an admin", () => {
    const onSetup = vi.fn();
    renderWithTheme(
      <FeatureUnavailable
        featureName="Sandboxes"
        isAdmin
        ownerActionLabel="Configure sandboxes"
        onOwnerAction={onSetup}
        technicalDetails="OMEGA_SANDBOX_ENABLED=false"
      />,
    );

    expect(screen.getByText("Sandboxes is not available")).toBeVisible();
    expect(
      screen.getByText(/not configured on this deployment yet/i),
    ).toBeVisible();
    expect(screen.queryByText(/ask your admin/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Configure sandboxes" }));
    expect(onSetup).toHaveBeenCalledTimes(1);

    // Technical details stay collapsed by default until expanded
    const toggle = screen.getByRole("button", { name: /Technical details/i });
    fireEvent.click(toggle);
    expect(screen.getByText("OMEGA_SANDBOX_ENABLED=false")).toBeVisible();
  });

  it("addresses members with their admin contact and omits owner action", () => {
    const onSetup = vi.fn();
    renderWithTheme(
      <FeatureUnavailable
        featureName="Deployments"
        isAdmin={false}
        adminName="Alex Rivera"
        ownerActionLabel="Configure deployments"
        onOwnerAction={onSetup}
      />,
    );

    expect(screen.getByText(/Contact Alex Rivera to request access/i)).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Configure deployments" }),
    ).toBeNull();
  });
});
