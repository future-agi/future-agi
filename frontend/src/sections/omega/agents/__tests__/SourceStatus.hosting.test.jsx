import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";
import {
  HOSTING_SETUP_DOCS,
  SourceStatusCard,
  hostedStatus,
} from "../list/SourceStatus";

describe("SourceStatus hosted deployment states", () => {
  it("shows disabled-hosting explanation, setup guide, and local Studio action for NOT_FOUND", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.NOT_FOUND,
        status: 404,
      }),
    });

    expect(status).toMatchObject({
      source: "hosted",
      retry: true,
      setupDocs: true,
      studio: true,
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);

    expect(
      screen.getByText(/Hosted agents are not enabled on this deployment/i),
    ).toBeInTheDocument();
    const docsLink = screen.getByRole("link", { name: "Setup guide" });
    expect(docsLink).toHaveAttribute("href", HOSTING_SETUP_DOCS);
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry hosted agents" }),
    ).toBeInTheDocument();
  });

  it("shows disabled-hosting guidance when the session exchange says Omega isn't available here", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: 503,
        code: "session_exchange_unavailable",
      }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(
      screen.getByText(/Ask your deployment admin to enable hosted deployments/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Setup guide" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
  });

  it.each([
    ["no answer", null],
    ["a 502", 502],
  ])(
    "reads the session exchange's %s as a load failure, not hosting off",
    (_label, status) => {
      const result = hostedStatus({
        isError: true,
        error: new OmegaError({
          state: OMEGA_STATE.UNAVAILABLE,
          status,
          code: "session_exchange_unavailable",
        }),
      });

      render(<SourceStatusCard status={result} onRetry={vi.fn()} />);
      expect(
        screen.getByText("Hosted agents couldn't load."),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(/not enabled on this deployment/i),
      ).not.toBeInTheDocument();
    },
  );

  it("says why a refusal happened in the refusal's own words, with Retry and Open Studio", () => {
    const message =
      "Omega couldn't confirm your Future AGI sign-in. Try again in a moment.";
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.REFUSED,
        status: 401,
        code: "unauthenticated",
        message,
      }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(screen.getByText(message)).toBeInTheDocument();
    expect(
      screen.queryByText(/workspace access does not include hosted agents/i),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry hosted agents" }),
    ).toBeInTheDocument();
  });

  it("uses the shared access sentence for a refusal that sent no words of its own", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({ state: OMEGA_STATE.REFUSED, status: 403 }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(
      screen.getByText(/Ask a workspace owner or admin if you need access\./),
    ).toBeInTheDocument();
  });

  it("keeps transient error copy and Retry while exposing Setup guide and Open Studio on generic UNAVAILABLE", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: 503,
      }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(screen.getByText("Hosted agents couldn't load.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Setup guide" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Retry hosted agents" }),
    ).toBeInTheDocument();
  });
});
