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

  it("shows disabled-hosting guidance when UNAVAILABLE carries a disabled code", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: 503,
        code: "not_configured",
      }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(
      screen.getByText(/Ask your deployment admin to enable hosted deployments/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Setup guide" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
  });

  it("shows workspace-access guidance and Open Studio without Retry on REFUSED", () => {
    const status = hostedStatus({
      isError: true,
      error: new OmegaError({
        state: OMEGA_STATE.REFUSED,
        status: 403,
      }),
    });

    render(<SourceStatusCard status={status} onRetry={vi.fn()} />);
    expect(
      screen.getByText(/workspace access does not include hosted agents/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry hosted agents" }),
    ).not.toBeInTheDocument();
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
