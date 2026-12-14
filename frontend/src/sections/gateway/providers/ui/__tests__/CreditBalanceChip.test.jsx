import React from "react";
import { describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { button } from "src/theme/overrides/components/button";

import CreditBalanceChip from "../CreditBalanceChip";

const baseTheme = createTheme({ palette: palette("light") });
const dsTheme = createTheme({
  palette: palette("light"),
  components: button(baseTheme),
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/gateway/utils/useCentralBillingCompat", () => ({
  useCentralBilling: () => ({
    creditsAvailable: true,
    credits: { available_usd: "34.99" },
  }),
}));

// The Credits chip sat at 30 px between two 38 px header
// buttons on Keys and Providers. It is as tall as the buttons beside it.
describe("Credits chip", () => {
  it("is as tall as the page header's 32 px buttons", () => {
    render(<CreditBalanceChip />, { theme: dsTheme });
    const chip = screen.getByRole("link", {
      name: "Usage balance $34.99, open Billing",
    });
    expect(chip).toHaveStyle({ height: "32px" });
  });
});
