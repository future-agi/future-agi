import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { DeploymentsApiProvider } from "../api/DeploymentsApiContext";
import DeployInstrumentStrip from "../components/DeployInstrumentStrip";
import AnyAgentFrameworkPanel from "../new/AnyAgentFrameworkPanel";
import CanaryDeckBar from "../detail/CanaryDeckBar";
import LivePlaygroundPanel from "../detail/LivePlaygroundPanel";

describe("Future AGI Deploy ANY AI Agent distinctive UI surfaces", () => {
  const sampleDeployment = {
    id: "dep-0123456789abcdef",
    name: "support-triage-agent",
    status: "live",
    liveRevision: 3,
    url: "https://agents.futureagi.com/dep-0123456789abcdef",
    canary: {
      status: "active",
      stableRevision: 3,
      canaryRevision: 4,
      trafficPct: 25,
      metrics: {
        evalScorePct: 92.4,
        p95Ms: 410,
        errorRatePct: 0.25,
        sampleCount: 120,
      },
    },
  };

  // Copy no server fact backs: the old fixed capability claims, and the
  // routing and framework fallbacks shown when nothing was reported (OME-1489).
  const UNREPORTED_COPY =
    /250 replicas|SIGTERM|BYOK markup|13 frameworks|Zero lock-in|Managed Memory|Progressive 1|\/studio\/v1|\/mcp|\/a2a|Single-revision|Traffic split active|Detected frameworks|Reported per deployment/;

  it("renders DeployInstrumentStrip with real operational telemetry and no fixed capability claims", () => {
    const { container, rerender } = render(
      <DeployInstrumentStrip deployments={[]} />,
    );
    expect(container.firstChild).toBeNull();

    rerender(
      <DeployInstrumentStrip
        deployments={[
          {
            ...sampleDeployment,
            metrics: { reqPerMin: 42 },
            replicas: { ready: 2 },
          },
        ]}
        deployableFrameworks={["Omega", "LangGraph.js"]}
      />,
    );
    const strip = screen.getByTestId("deploy-instrument-strip");
    expect(strip).toBeTruthy();
    expect(screen.getByText(/1 live/)).toBeTruthy();
    expect(screen.getByText(/1 active canary/)).toBeTruthy();
    expect(screen.getByText("Canary traffic split: 25%")).toBeTruthy();
    expect(screen.getByText(/42 req\/min/)).toBeTruthy();
    const frameworks = screen.getByTestId("deploy-instrument-frameworks");
    expect(frameworks.textContent).toContain("2 frameworks");
    expect(frameworks.textContent).toContain("Omega · LangGraph.js");
    expect(strip.textContent).not.toMatch(UNREPORTED_COPY);
  });

  it("shows only reported facts for one failed deployment with no capability facts (OME-1489)", () => {
    const failed = {
      id: "dep-failed-0001",
      name: "first-try",
      status: "failed",
      liveRevision: null,
      url: null,
    };
    const { rerender } = render(
      <DeployInstrumentStrip deployments={[failed]} />,
    );
    const strip = screen.getByTestId("deploy-instrument-strip");
    expect(strip.textContent).toContain("0 live · 0 rolling · 0 stopped");
    expect(strip.textContent).toContain("No active canaries");
    expect(strip.textContent).not.toMatch(UNREPORTED_COPY);
    expect(screen.queryByTestId("deploy-instrument-frameworks")).toBeNull();
    expect(screen.queryByTestId("deploy-instrument-routing")).toBeNull();

    // A framework on a deployment record is not what the install can deploy:
    // without an install fact the framework tile stays absent.
    rerender(
      <DeployInstrumentStrip
        deployments={[{ ...failed, framework: "LangGraph (Python)" }]}
        deployableFrameworks={[]}
      />,
    );
    expect(screen.queryByTestId("deploy-instrument-frameworks")).toBeNull();
    expect(
      screen.getByTestId("deploy-instrument-strip").textContent,
    ).not.toMatch(/LangGraph/);

    // An active canary without a reported split names no routing strategy.
    rerender(
      <DeployInstrumentStrip
        deployments={[
          { ...failed, status: "live", canary: { status: "active" } },
        ]}
      />,
    );
    expect(screen.getByText(/1 active canary/)).toBeTruthy();
    expect(screen.queryByTestId("deploy-instrument-routing")).toBeNull();
    expect(
      screen.getByTestId("deploy-instrument-strip").textContent,
    ).not.toMatch(UNREPORTED_COPY);
  });

  it("renders AnyAgentFrameworkPanel with the projects that deploy, the file check and controlled tracing", () => {
    const onToggleTracing = vi.fn();
    render(
      <AnyAgentFrameworkPanel
        tracingEnabled={false}
        onToggleTracing={onToggleTracing}
        cliReleased
        langgraphReleased
      />,
    );
    expect(screen.getByTestId("framework-tile-omega")).toBeTruthy();
    expect(screen.getByTestId("framework-tile-langgraph-js")).toBeTruthy();
    expect(screen.getByText(/omega deploy --project \./)).toBeTruthy();

    const checkboxes = screen.getAllByRole("checkbox");
    expect(checkboxes).toHaveLength(1);
    const tracingBox = screen.getByTestId("preflight-tracing-checkbox");
    expect(tracingBox).not.toBeChecked();
    fireEvent.click(tracingBox);
    expect(onToggleTracing).toHaveBeenCalledWith(true);

    // Python langgraph.json must not be misdetected as JS/TS due to ".js" inside "langgraph.json".
    fireEvent.change(screen.getByTestId("any-agent-detect-input"), {
      target: { value: 'langgraph.json {"graphs": {"agent": "./graph.py:graph"}}' },
    });
    expect(screen.getByTestId("any-agent-detect-evidence").textContent).toContain(
      "LangGraph (Python)",
    );

    fireEvent.change(screen.getByTestId("any-agent-detect-input"), {
      target: { value: '{"graphs": {"agent": "./src/graph.ts:graph"}}' },
    });
    expect(screen.getByTestId("any-agent-detect-evidence").textContent).toContain(
      "LangGraph (JS/TS)",
    );

    fireEvent.click(screen.getByTestId("toggle-tier-limits"));
    expect(screen.getByTestId("production-tier-limits-table")).toBeTruthy();
    expect(screen.getByTestId("production-tier-limits-table").textContent).toContain("0→10");
  });

  it("renders CanaryDeckBar idle state when no canary exists and wires API when active", async () => {
    const api = {
      canaryPromote: vi.fn().mockResolvedValue({
        canary: { trafficPct: 50, status: "active" },
      }),
      canaryRollback: vi.fn().mockResolvedValue({
        canary: { trafficPct: 0, status: "rolled_back" },
      }),
      invokeEndpoint: vi.fn().mockResolvedValue({
        runId: "run_real_1",
        output: "Real agent response",
        latencyMs: 120,
        spans: [{ name: "agent.invoke", ms: 120 }],
      }),
    };

    const { rerender } = render(
      <DeploymentsApiProvider api={api}>
        <CanaryDeckBar deployment={{ ...sampleDeployment, canary: null }} />
        <LivePlaygroundPanel deployment={{ ...sampleDeployment, status: "failed" }} />
      </DeploymentsApiProvider>,
    );
    expect(screen.getByText("No active canary rollout")).toBeTruthy();
    expect(screen.getByTestId("playground-unavailable-alert")).toBeTruthy();
    expect(screen.getByTestId("playground-invoke-btn")).toBeDisabled();

    rerender(
      <DeploymentsApiProvider api={api}>
        <CanaryDeckBar deployment={sampleDeployment} />
        <LivePlaygroundPanel deployment={sampleDeployment} />
      </DeploymentsApiProvider>,
    );
    expect(screen.getByTestId("canary-operations-deck")).toBeTruthy();
    fireEvent.click(screen.getByTestId("canary-promote-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("canary-notice").textContent).toContain("50%"),
    );
    expect(api.canaryPromote).toHaveBeenCalledWith(sampleDeployment.id, {
      targetPct: 50,
    });

    fireEvent.click(screen.getByTestId("canary-rollback-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("canary-notice").textContent).toContain("Rolled back"),
    );
    expect(api.canaryRollback).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByTestId("playground-prompt-input"), {
      target: { value: "Check health" },
    });
    fireEvent.click(screen.getByTestId("playground-invoke-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("playground-output").textContent).toContain(
        "Real agent response",
      ),
    );
    expect(api.invokeEndpoint).toHaveBeenCalledTimes(1);
  });

  it("renders a customer-safe notice and disables canary controls on HTTP 501 promote", async () => {
    const err501 = Object.assign(
      new Error("Canary promotion is not enabled on this runtime."),
      { status: 501 },
    );
    const api = {
      canaryPromote: vi.fn().mockRejectedValue(err501),
      canaryRollback: vi.fn(),
    };

    render(
      <DeploymentsApiProvider api={api}>
        <CanaryDeckBar deployment={sampleDeployment} />
      </DeploymentsApiProvider>,
    );

    fireEvent.click(screen.getByTestId("canary-promote-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("canary-unsupported").textContent).toContain(
        "Canary promotion is not enabled on this runtime.",
      ),
    );
    expect(screen.queryByTestId("canary-error")).toBeNull();
    expect(screen.getByTestId("canary-promote-btn")).toBeDisabled();
    expect(screen.getByTestId("canary-rollback-btn")).toBeDisabled();
  });

  it("falls back to a clear HTTP 501 notice and disables controls on HTTP 501 rollback", async () => {
    const api = {
      canaryPromote: vi.fn(),
      canaryRollback: vi.fn().mockRejectedValue({ status: 501 }),
    };

    render(
      <DeploymentsApiProvider api={api}>
        <CanaryDeckBar deployment={sampleDeployment} />
      </DeploymentsApiProvider>,
    );

    fireEvent.click(screen.getByTestId("canary-rollback-btn"));
    await waitFor(() =>
      expect(screen.getByTestId("canary-unsupported").textContent).toContain(
        "HTTP 501",
      ),
    );
    expect(screen.queryByTestId("canary-error")).toBeNull();
    expect(screen.getByTestId("canary-promote-btn")).toBeDisabled();
    expect(screen.getByTestId("canary-rollback-btn")).toBeDisabled();
  });
});
