/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const mocks = vi.hoisted(() => ({ role: "Owner" }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) => (
    <span data-tooltip={title || ""}>{children}</span>
  ),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { view: true, edit: true, run: true, manage: true, download: true },
    status: "ready",
    reason: () => null,
  }),
}));

import DatasetOptimizationHeaderComponent from "../DatasetOptimization/DatasetOptimizationHeaderComponent";

const theme = createTheme({ palette: palette("light") });

function wrapWithApp(
  ui,
  { role = "Owner", route = "/dashboard/develop/ds-1", licensed = true } = {},
) {
  mocks.role = role;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      deployment_flavor: "self_hosted_ee_image",
      features: { optimization: { allowed: licensed } },
    },
  });
  return render(
    <AuthContext.Provider value={{ authenticated: true, role }}>
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={[route]}>
            <Routes>
              <Route path="/dashboard/develop/:dataset" element={ui} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>
    </AuthContext.Provider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});
afterEach(() => cleanup());

describe("Optimization run permissions", () => {
  it("lets an unlicensed owner stop a run but blocks reruns", () => {
    wrapWithApp(
      <>
        <DatasetOptimizationHeaderComponent
          optimization={{ id: "opt-1", status: "running" }}
          isLoading={false}
        />
        <DatasetOptimizationHeaderComponent
          optimization={{ id: "opt-2", status: "completed" }}
          isLoading={false}
        />
      </>,
      { licensed: false },
    );
    expect(
      screen.getByRole("button", { name: "Stop Optimization" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", {
        name: /Rerun Optimization.*Enterprise license required/,
      }),
    ).toBeDisabled();
  });

  it("disables Stop and Rerun for Viewers", async () => {
    wrapWithApp(
      <>
        <DatasetOptimizationHeaderComponent
          optimization={{
            id: "opt-1",
            optimiserName: "My Opt",
            optimiserType: "gepa",
            model: "gpt-4o",
            status: "running",
          }}
          isLoading={false}
        />
        <DatasetOptimizationHeaderComponent
          optimization={{
            id: "opt-2",
            optimiserName: "Done Opt",
            optimiserType: "gepa",
            model: "gpt-4o",
            status: "completed",
          }}
          isLoading={false}
        />
      </>,
      { role: "Viewer" },
    );

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Stop Optimization" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Rerun Optimization" }),
      ).toBeDisabled();
    });
  });
});
