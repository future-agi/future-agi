import React from "react";
import { QueryClient } from "@tanstack/react-query";
import { act, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Outlet, useRoutes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";

import { NavSectionVertical } from "src/components/nav-section";
import { useShellNavData } from "src/layouts/dashboard/useShellNavData";
import { paths } from "src/routes/paths";
import { omegaDashboardRoutes } from "src/routes/sections/omega";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { ShellTestProviders } from "src/sections/omega/shell/__tests__/test-providers";
import { settleOmegaConsoleSwitch } from "src/sections/omega/shell/flags";
import { resetGatewayProbe } from "src/sections/omega/shell/gatewayProbe";
import { OMEGA_PRODUCT } from "src/sections/omega/shell/rollout";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import axios from "src/utils/axios";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { role: "Owner" } }),
}));

function DashboardWithNav() {
  const data = useShellNavData();
  return (
    <>
      <NavSectionVertical data={data} />
      <Outlet />
    </>
  );
}

function Router() {
  const availability = useOmegaConsole();
  return useRoutes([
    {
      path: "/dashboard",
      element: <DashboardWithNav />,
      children: omegaDashboardRoutes(availability),
    },
  ]);
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  resetGatewayProbe();
});

it("keeps Agent infrastructure hidden on a direct Sandboxes load without a live gateway", async () => {
  vi.stubEnv("VITE_OMEGA_CONSOLE", "");
  vi.stubEnv("VITE_OMEGA_API_BASE", "");
  vi.stubGlobal("__FUTURE_AGI_CONFIG__", {});
  vi.spyOn(axios, "get").mockResolvedValue({
    data: capabilitiesAnswer({ admitted: [OMEGA_PRODUCT.SANDBOXES] }),
  });
  let answerHealthz;
  const healthz = new Promise((resolve) => {
    answerHealthz = resolve;
  });
  const fetch = vi.fn((url) => {
    if (url === "/omega/api/healthz") return healthz;
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);

  // Start the page's availability probe before the first render, as main.jsx does.
  const settled = settleOmegaConsoleSwitch();
  render(
    <ShellTestProviders queryClient={new QueryClient()}>
      <MemoryRouter initialEntries={[paths.dashboard.sandboxes.root]}>
        <Router />
      </MemoryRouter>
    </ShellTestProviders>,
  );

  const nav = within(screen.getByRole("navigation", { name: "Main" }));
  expect(nav.getByText("Build")).toBeInTheDocument();
  expect(nav.queryByText("Agent infrastructure")).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledWith(
    "/omega/api/healthz",
    expect.objectContaining({ method: "GET" }),
  );

  await act(async () => {
    answerHealthz(Response.json({ live: false }));
    await settled;
  });

  expect(screen.getByTestId("omega-not-enabled")).toBeInTheDocument();
  expect(nav.queryByText("Agent infrastructure")).not.toBeInTheDocument();
});
