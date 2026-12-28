import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// The app's router with its own guards and its own question to the server.
const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, post: vi.fn() },
}));
vi.mock("src/utils/googleAnalytics", () => ({ initGoogleAnalytics: vi.fn() }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: null, authenticated: false, loading: false }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/sections/omega/shell/useOmegaConsole", () => ({
  useOmegaConsole: () => ({ enabled: false, pending: false }),
}));
vi.mock("src/pages/auth/jwt/register", () => ({
  default: () => <div>Register form ready</div>,
}));

import Router from "../index";
import "src/sections/auth/jwt/signup-unreachable";

vi.setConfig({ testTimeout: 30_000 });

const open = (url) =>
  render(
    <HelmetProvider>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retryDelay: 1 } } })
        }
      >
        <MemoryRouter initialEntries={[url]}>
          <Router />
        </MemoryRouter>
      </QueryClientProvider>
    </HelmetProvider>,
  );
const asked = () =>
  mocks.get.mock.calls.filter(([url]) => /deployment-info/.test(url)).length;
const settle = () => new Promise((resolve) => setTimeout(resolve, 500));

describe("the sign-up address while the server cannot be reached", () => {
  beforeEach(() => {
    mocks.get.mockReset().mockRejectedValue({ statusCode: 502 });
  });

  it.each(["/auth/jwt/register", "/auth/signup"])(
    "%s says so, stops asking, and opens when the server answers again",
    async (url) => {
      open(url);
      const retry = await screen.findByRole(
        "button",
        { name: "Try again" },
        { timeout: 10_000 },
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Unable to reach the server.",
      );
      const before = asked();
      expect(before).toBeLessThanOrEqual(4);
      await settle();
      expect(asked()).toBe(before);

      mocks.get.mockResolvedValue({
        data: {
          result: {
            mode: "oss",
            account_exists: true,
            public_signup_open: true,
          },
        },
      });
      fireEvent.click(retry);
      expect(
        await screen.findByText("Register form ready", {}, { timeout: 10_000 }),
      ).toBeInTheDocument();
      expect(asked()).toBe(before + 1);
    },
  );
});
