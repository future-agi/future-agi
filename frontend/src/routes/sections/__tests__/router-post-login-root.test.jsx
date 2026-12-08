import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { paths } from "src/routes/paths";
import Router from "../index";

// The real Router and the real post-login path hook, fed a cached
// deployment-info response. Only the guards and the dashboard layout are
// stubbed, so the test shows which URL the root route ends on.
const authState = { user: { organization_role: "Owner" } };

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => children ?? <Outlet />,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/pages/dashboard/get-started/GetStarted", () => ({
  default: () => null,
}));

function CurrentUrl() {
  return <p data-testid="url">{useLocation().pathname}</p>;
}

function renderRootAs(mode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  return render(
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <MemoryRouter initialEntries={["/"]}>
          <Router />
          <CurrentUrl />
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

describe("Router root with a stored post-login path", () => {
  beforeEach(() => {
    localStorage.clear();
    // Self-hosted first-run checks already passed.
    localStorage.setItem("oss_validation_done", "true");
  });

  it.each(["/dashboard/falcon-ai", "/Dashboard/Falcon-AI/abc"])(
    "lands on get-started for a stored Falcon AI page on self-hosted (stored=%j)",
    async (stored) => {
      localStorage.setItem("redirectUrl", stored);
      renderRootAs("oss");

      expect(
        await screen.findByText(
          paths.dashboard.getstarted,
          {},
          { timeout: 5000 },
        ),
      ).toBeTruthy();
      // The root route only reads the stored value.
      expect(localStorage.getItem("redirectUrl")).toBe(stored);
    },
  );
});
