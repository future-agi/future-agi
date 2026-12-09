import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, afterEach } from "vitest";
import { act, cleanup, render, screen } from "src/utils/test-utils";
import { ensureWebStorage } from "src/sections/omega/shell/__tests__/test-providers";
import {
  resetGatewayProbe,
  settleGatewayProbe,
} from "src/sections/omega/shell/gatewayProbe";

const authState = vi.hoisted(() => ({ authenticated: false }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));

import NotFoundView from "../not-found-view";

ensureWebStorage();

function renderStandalone404() {
  const client = new QueryClient();
  client.setQueryData(["deployment-info"], {
    data: { result: { mode: "oss" } },
  });
  render(
    <QueryClientProvider client={client}>
      <NotFoundView />
    </QueryClientProvider>,
  );
}

describe("Not found recovery", () => {
  afterEach(() => {
    cleanup();
    authState.authenticated = false;
    resetGatewayProbe();
    vi.unstubAllEnvs();
  });

  it("sends an authenticated visitor to the post-login page", () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    authState.authenticated = true;

    renderStandalone404();

    expect(screen.getByRole("link", { name: /back to home/i })).toHaveAttribute(
      "href",
      "/dashboard/get-started",
    );
  });

  it("waits for the gateway before linking to the landing page", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "");
    authState.authenticated = true;
    let respond;
    const settled = settleGatewayProbe({
      fetchImpl: () =>
        new Promise((resolve) => {
          respond = resolve;
        }),
    });

    renderStandalone404();

    expect(
      screen.getByRole("button", { name: /back to home/i }),
    ).toBeDisabled();

    await act(async () => {
      respond({
        ok: true,
        headers: new Headers({ "content-type": "application/json" }),
        json: async () => ({ live: true }),
      });
      await settled;
    });

    expect(screen.getByRole("link", { name: /back to home/i })).toHaveAttribute(
      "href",
      "/dashboard/home",
    );
  });

  it("keeps unauthenticated recovery pointed at the root", () => {
    render(<NotFoundView />);

    expect(screen.getByRole("link", { name: /back to home/i })).toHaveAttribute(
      "href",
      "/",
    );
  });
});
