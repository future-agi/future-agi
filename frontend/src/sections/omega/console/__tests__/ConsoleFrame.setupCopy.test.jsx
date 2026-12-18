import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ConsoleFrame from "../ConsoleFrame";

const roleState = vi.hoisted(() => ({
  orgLevel: 15,
  orgRole: "owner",
  wsLevel: 0,
  wsRole: "member",
}));

vi.mock("@sentry/react", () => ({
  captureEvent: vi.fn(),
  addBreadcrumb: vi.fn(),
  startInactiveSpan: vi.fn(() => ({ end: () => {} })),
}));
vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({
    frameShown: false,
    setFrameShown: vi.fn(),
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: roleState.orgLevel,
    currentOrganizationRole: roleState.orgRole,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: roleState.wsLevel,
    currentWorkspaceRole: roleState.wsRole,
  }),
}));

function renderConsoleFrame() {
  return render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={<ConsoleFrame mintAssertion={vi.fn()} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
}

describe("ConsoleFrame not-configured setup panel copy", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    globalThis.fetch = vi.fn().mockResolvedValue({ status: 404 });
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("shows admins the exact INSTALLATION.md and deploy/README.md guide pointer", async () => {
    roleState.orgLevel = 15;
    roleState.orgRole = "owner";
    roleState.wsLevel = 0;
    roleState.wsRole = "member";

    renderConsoleFrame();

    await waitFor(() => {
      expect(screen.getByTestId("omega-tab-console")).toHaveAttribute(
        "data-state",
        "not-configured",
      );
    });
    expect(
      screen.getByText(/Omega Console is not configured on this deployment/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Omega gateway and Console \(optional\)/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/INSTALLATION\.md/i)).toBeInTheDocument();
    expect(
      screen.getByText(/deploy\/README\.md#omega-console/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/VITE_OMEGA_CONSOLE_URL/)).toBeInTheDocument();
  });

  it("shows non-admins the plain workspace-admin message without operator setup instructions", async () => {
    roleState.orgLevel = 4;
    roleState.orgRole = "member";
    roleState.wsLevel = 4;
    roleState.wsRole = "member";

    renderConsoleFrame();

    await waitFor(() => {
      expect(screen.getByTestId("omega-tab-console")).toHaveAttribute(
        "data-state",
        "not-configured",
      );
    });
    expect(
      screen.getByText(
        "Ask your workspace admin to configure Omega Console for this deployment.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/INSTALLATION\.md/i)).not.toBeInTheDocument();
  });
});
