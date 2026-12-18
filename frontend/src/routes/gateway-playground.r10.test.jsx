import React, { Suspense } from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Outlet, useLocation, useRoutes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

import { paths } from "./paths";
import { dashboardRoutes } from "./sections/dashboard";

// The bare playground URL names no model, so there is nothing to hand to
// Prompts: it stays in the gateway console and shows the gateway's own
// not-found page instead of opening another product without a word.

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = /** @type {typeof import("src/utils/axios")} */ (
    await importOriginal()
  );
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(async (url) => {
        if (url === actual.endpoints.gateway.list)
          return { data: { result: [{ id: "gw-1" }] } };
        throw new Error(`unmocked GET ${url}`);
      }),
    },
  };
});

const testTheme = createTheme({ palette: palette("light") });

function renderUrl(url) {
  const location = { pathname: null };
  const LocationProbe = () => {
    location.pathname = useLocation().pathname;
    return null;
  };
  const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: true });
  const gatewayRoute = dashboardRoute.children.find(
    (child) => child.path === "gateway",
  );
  const routes = [
    {
      path: "/dashboard",
      element: (
        <Suspense fallback={null}>
          <Outlet />
        </Suspense>
      ),
      children: [
        gatewayRoute,
        { path: "*", element: <div data-testid="outside-gateway" /> },
      ],
    },
  ];
  const Routes = () => useRoutes(routes);
  render(
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider theme={testTheme}>
          <MemoryRouter initialEntries={[url]}>
            <LocationProbe />
            <Routes />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return location;
}

describe("gateway playground URL without a model", () => {
  it("stays in the gateway console on its not-found page", async () => {
    const location = renderUrl("/dashboard/gateway/playground");
    expect(
      await screen.findByRole("heading", { name: "Page not found" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("outside-gateway")).toBeNull();
    expect(location.pathname).toBe("/dashboard/gateway/playground");
  });

  it("offers the way back to the gateway overview", async () => {
    const location = renderUrl("/dashboard/gateway/playground");
    const action = await screen.findByRole("button", {
      name: "Go to overview",
    });
    await userEvent.click(action);
    expect(location.pathname).toBe(paths.dashboard.gateway.overview);
  });
});
