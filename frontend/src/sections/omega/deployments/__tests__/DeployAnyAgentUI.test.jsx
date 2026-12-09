import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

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
  };

  it("renders DeployInstrumentStrip with operational telemetry", () => {
    render(<DeployInstrumentStrip deployments={[sampleDeployment]} />);
    expect(screen.getByTestId("deploy-instrument-strip")).toBeTruthy();
    expect(screen.getByText(/1 live/)).toBeTruthy();
    expect(screen.getByText(/13 frameworks/)).toBeTruthy();
  });

  it("renders AnyAgentFrameworkPanel with 13 frameworks, live auto-detect, and tier limits", () => {
    const onSelect = vi.fn();
    render(<AnyAgentFrameworkPanel onSelectFramework={onSelect} />);
    expect(screen.getByTestId("framework-tile-omega")).toBeTruthy();
    expect(screen.getByTestId("framework-tile-langgraph-py")).toBeTruthy();
    expect(screen.getByTestId("framework-tile-crewai")).toBeTruthy();
    expect(screen.getByTestId("framework-tile-mcp-server")).toBeTruthy();

    fireEvent.change(screen.getByTestId("any-agent-detect-input"), {
      target: { value: '{"graphs": {"agent": "./src/graph.ts:graph"}}' },
    });
    expect(screen.getByTestId("any-agent-detect-evidence").textContent).toContain(
      "LangGraph (JS/TS)",
    );

    fireEvent.click(screen.getByTestId("toggle-tier-limits"));
    expect(screen.getByTestId("production-tier-limits-table")).toBeTruthy();
  });

  it("renders CanaryDeckBar (promote & 1-click rollback) and LivePlaygroundPanel", () => {
    render(
      <>
        <CanaryDeckBar deployment={sampleDeployment} />
        <LivePlaygroundPanel deployment={sampleDeployment} />
      </>,
    );
    expect(screen.getByTestId("canary-operations-deck")).toBeTruthy();
    fireEvent.click(screen.getByTestId("canary-promote-btn"));
    expect(screen.getByTestId("canary-notice").textContent).toContain("50%");

    fireEvent.click(screen.getByTestId("canary-rollback-btn"));
    expect(screen.getByTestId("canary-notice").textContent).toContain("rollback");

    fireEvent.click(screen.getByTestId("playground-invoke-btn"));
    expect(screen.getByTestId("playground-output").textContent).toContain("Durable memory");
  });
});
