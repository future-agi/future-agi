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

// An unknown AI Gateway URL stays in the gateway console: the gateway rail
// and page frame stay, the page says what happened in words (no HTTP code)
// and offers one way back to the gateway overview. It never falls through
// to the app-wide 404 outside the shell.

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

describe("unknown AI Gateway URL", () => {
  it.each([
    "/dashboard/gateway/no-such-page",
    "/dashboard/gateway/no/such/page",
  ])("%s renders a not-found page inside the gateway console", async (url) => {
    const location = renderUrl(url);
    expect(
      await screen.findByRole("heading", { name: "Page not found" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("outside-gateway")).toBeNull();
    expect(location.pathname).toBe(url);
    expect(document.body.textContent).not.toMatch(/404/);
  });

  it("offers one action back to the gateway overview", async () => {
    const location = renderUrl("/dashboard/gateway/no-such-page");
    const action = await screen.findByRole("button", {
      name: "Go to overview",
    });
    expect(screen.getAllByRole("button")).toHaveLength(1);
    await userEvent.click(action);
    expect(location.pathname).toBe(paths.dashboard.gateway.overview);
  });
});
