import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { NOW, fakeHosted, hostedList } from "./fixtures/agentRegistry";
import { renderAgents } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const { default: AgentRecordPage } = await import("../AgentRecordPage");

const [supportTriage] = hostedList.agents;
const hostedRoute = (agent) =>
  `/dashboard/deployments/agents/hosted/${agent.id}`;

describe("AgentRecordPage Evals, Memory, and Waiting Approvals tabs (OME-1276)", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(NOW);
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders populated Evals, Memory, and Waiting Approvals panels", async () => {
    const enriched = {
      ...supportTriage,
      evals: [
        {
          id: "ev-1",
          name: "Groundedness",
          score: 0.94,
          status: "Passing",
          updatedAt: new Date(NOW - 10 * 60 * 1000).toISOString(),
        },
      ],
      memory: {
        entries: [
          {
            id: "mem-1",
            key: "customer_preferences",
            scope: "workspace",
            summary: "42 entries",
            updatedAt: new Date(NOW - 30 * 60 * 1000).toISOString(),
          },
        ],
      },
      waitingApprovals: [
        {
          id: "app-1",
          action: "refund_order",
          runId: "run-991",
          status: "Pending",
          requestedAt: new Date(NOW - 5 * 60 * 1000).toISOString(),
        },
      ],
    };
    const hosted = fakeHosted({
      get: vi.fn(async () => enriched),
    });

    renderAgents(<AgentRecordPage />, {
      route: hostedRoute(enriched),
      hosted,
    });

    await screen.findByRole("heading", { level: 1, name: enriched.name });
    expect(screen.getByTestId("agent-tab-approvals")).toHaveTextContent(
      "Waiting Approvals (1)",
    );

    fireEvent.click(screen.getByTestId("agent-tab-evals"));
    const evalsPanel = screen.getByTestId("agent-panel-evals");
    expect(within(evalsPanel).getByText("Groundedness")).toBeInTheDocument();
    expect(within(evalsPanel).getByText("94%")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("agent-tab-memory"));
    const memoryPanel = screen.getByTestId("agent-panel-memory");
    expect(
      within(memoryPanel).getByText("customer_preferences"),
    ).toBeInTheDocument();
    expect(within(memoryPanel).getByText("42 entries")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("agent-tab-approvals"));
    const approvalsPanel = screen.getByTestId("agent-panel-approvals");
    expect(
      within(approvalsPanel).getByText("refund_order"),
    ).toBeInTheDocument();
    expect(within(approvalsPanel).getByText("run-991")).toBeInTheDocument();
  });

  it("hides Evals, Memory, and Waiting Approvals when the record does not carry those fields", async () => {
    // The registry contract record has no evals, memory or approvals fields.
    // A missing field must not read as "nothing recorded" (OME-1856).
    expect(supportTriage).not.toHaveProperty("evals");
    expect(supportTriage).not.toHaveProperty("evaluations");
    expect(supportTriage).not.toHaveProperty("memory");
    expect(supportTriage).not.toHaveProperty("waitingApprovals");
    expect(supportTriage).not.toHaveProperty("approvals");

    renderAgents(<AgentRecordPage />, {
      route: hostedRoute(supportTriage),
    });

    await screen.findByRole("heading", { level: 1, name: supportTriage.name });

    expect(screen.getByTestId("agent-tab-overview")).toBeInTheDocument();
    expect(screen.queryByTestId("agent-tab-evals")).not.toBeInTheDocument();
    expect(screen.queryByTestId("agent-tab-memory")).not.toBeInTheDocument();
    expect(screen.queryByTestId("agent-tab-approvals")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/No evaluations recorded for this agent yet/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/No memory entries stored for this agent yet/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/No approvals waiting for this agent/i),
    ).not.toBeInTheDocument();
  });

  it("renders truthful empty states when the record carries empty lists", async () => {
    const emptyLists = {
      ...supportTriage,
      evals: [],
      memory: { entries: [] },
      waitingApprovals: [],
    };
    const hosted = fakeHosted({
      get: vi.fn(async () => emptyLists),
    });

    renderAgents(<AgentRecordPage />, {
      route: hostedRoute(emptyLists),
      hosted,
    });

    await screen.findByRole("heading", { level: 1, name: emptyLists.name });
    expect(screen.getByTestId("agent-tab-approvals")).toHaveTextContent(
      /^Waiting Approvals$/,
    );

    fireEvent.click(screen.getByTestId("agent-tab-evals"));
    expect(
      screen.getByText(/No evaluations recorded for this agent yet/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("agent-tab-memory"));
    expect(
      screen.getByText(/No memory entries stored for this agent yet/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("agent-tab-approvals"));
    expect(
      screen.getByText(/No approvals waiting for this agent/i),
    ).toBeInTheDocument();
  });
});
