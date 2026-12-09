/* eslint-disable react/prop-types */
import React from "react";
import { onlineManager } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

const terminalCrash = vi.hoisted(() => ({ shouldThrow: false }));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("../detail/SandboxLiveTabs", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    SandboxTerminalPane: function MockTerminalPane(props) {
      if (terminalCrash.shouldThrow) {
        throw new Error("Simulated terminal render failure");
      }
      return <div data-testid="mock-terminal-ok">{props.sandbox.name}</div>;
    },
  };
});

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");

const SANDBOX_ID = "sbx_0123456789abcdef01234567";

describe("SandboxDetailPage paused state & error boundary (OME-595)", () => {
  beforeEach(() => {
    terminalCrash.shouldThrow = false;
    onlineManager.setOnline(true);
    Object.assign(session, {
      state: "ready",
      code: null,
      title: null,
      message: null,
      retryAfter: null,
    });
  });

  afterEach(() => {
    onlineManager.setOnline(true);
    terminalCrash.shouldThrow = false;
    vi.restoreAllMocks();
  });

  it("renders a truthful offline/paused state when React Query is paused without data", async () => {
    onlineManager.setOnline(false);
    const api = fakeApi({
      get: vi.fn(async () => sandboxView({ id: SANDBOX_ID })),
    });

    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: `/dashboard/sandboxes/${SANDBOX_ID}`,
      path: "/dashboard/sandboxes/:id/:tab?",
    });

    expect(
      await screen.findByTestId("sandbox-detail-paused"),
    ).toHaveTextContent(/Waiting for connection/i);
    expect(
      screen.getByTestId("sandbox-detail-paused-retry"),
    ).toBeInTheDocument();
  });

  it("catches render errors in the section ErrorBoundary and recovers on retry", async () => {
    const consoleSpy = vi
      .spyOn(console, "error")
      .mockImplementation(() => {});
    terminalCrash.shouldThrow = true;
    const api = fakeApi({
      get: vi.fn(async () => sandboxView({ id: SANDBOX_ID, name: "demo-box" })),
    });

    renderSandboxes(<SandboxDetailPage />, {
      api,
      route: `/dashboard/sandboxes/${SANDBOX_ID}`,
      path: "/dashboard/sandboxes/:id/:tab?",
    });

    expect(
      await screen.findByTestId("sandbox-detail-error-boundary"),
    ).toHaveTextContent(/Something went wrong displaying this sandbox/i);

    terminalCrash.shouldThrow = false;
    fireEvent.click(screen.getByTestId("sandbox-detail-boundary-retry"));

    await waitFor(() =>
      expect(screen.getByTestId("mock-terminal-ok")).toHaveTextContent(
        "demo-box",
      ),
    );
    consoleSpy.mockRestore();
  });
});
