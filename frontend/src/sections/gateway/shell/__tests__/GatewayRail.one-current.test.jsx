import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import GatewayRail from "../GatewayRail";
import { gatewayRailGroups } from "../gateway-rail";

// Connectors in the Future AGI nav opens /dashboard/gateway/connectors, and
// the rail takes the nav's place. On that page the rail marks exactly one
// item, Connectors, even where the deployment has the connector catalog off
// (the page itself says so): it is the current link there, not a disabled row.

const state = vi.hoisted(() => ({
  pathname: "/dashboard/gateway/connectors",
}));
vi.mock("src/routes/hooks", () => ({ usePathname: () => state.pathname }));

const CONNECTORS = "/dashboard/gateway/connectors";
const NOT_AVAILABLE = "Not available in this deployment";

function renderRail(collapsed) {
  render(
    <MemoryRouter>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <GatewayRail
          groups={gatewayRailGroups({ integrationsOff: true })}
          collapsed={collapsed}
        />
      </ThemeProvider>
    </MemoryRouter>,
  );
  return screen.getByRole("navigation", { name: "AI Gateway" });
}

beforeEach(() => {
  state.pathname = CONNECTORS;
});

describe.each([false, true])(
  "the AI Gateway rail on the Connectors page (collapsed=%s)",
  (collapsed) => {
    it("marks Connectors as the one current item with the catalog off", () => {
      const nav = renderRail(collapsed);
      const current = nav.querySelectorAll('[aria-current="page"]');
      expect(current).toHaveLength(1);
      expect(current[0]).toHaveAttribute("href", CONNECTORS);
      expect(nav.querySelectorAll(".active")).toHaveLength(1);
      expect(current[0].querySelector(".Mui-disabled")).toBeNull();
      expect(within(nav).queryByText(NOT_AVAILABLE)).toBeNull();
    });

    it("keeps Connectors switched off on the other gateway pages", () => {
      state.pathname = "/dashboard/gateway/logs";
      const nav = renderRail(collapsed);
      expect(nav.querySelector(`a[href="${CONNECTORS}"]`)).toBeNull();
      const current = nav.querySelectorAll('[aria-current="page"]');
      expect(current).toHaveLength(1);
      expect(current[0]).toHaveAttribute("href", "/dashboard/gateway/logs");
      if (!collapsed) {
        expect(within(nav).getByText(NOT_AVAILABLE)).toBeInTheDocument();
      }
    });

    it("shows row hover only after the pointer moves over the rail", () => {
      const nav = renderRail(collapsed);
      expect(nav).toHaveAttribute("data-hover-ready", "false");
      fireEvent.mouseMove(nav);
      expect(nav).toHaveAttribute("data-hover-ready", "true");
    });
  },
);
