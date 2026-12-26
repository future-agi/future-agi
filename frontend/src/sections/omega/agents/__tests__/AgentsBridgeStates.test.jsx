// What the Agents list and record pages show for each answer of the Studio
// bridge (FA-AGENTS-BRIDGE-SPEC-r1), and how they hold its hidden frame.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { LOCAL_PROBLEM, createLocalRegistry } from "../api/localRegistry";
import {
  fakeLocal,
  hostedList,
  localError,
  localList,
} from "./fixtures/agentRegistry";
import {
  STUDIO_URL,
  bridgeFrames,
  hiddenStudioPeer,
} from "./fixtures/studioFrame";
import { renderAgents } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const { default: AgentsListPage } = await import("../AgentsListPage");
const { default: AgentRecordPage } = await import("../AgentRecordPage");

const [supportTriage] = hostedList.agents;
const [researchAssistant, nightlyReport] = localList.agents;
const localRoute = (agent) => `/dashboard/deployments/agents/local/${agent.id}`;

const failingLocal = (kind) =>
  fakeLocal({
    list: vi.fn(async () => {
      throw localError(kind);
    }),
    get: vi.fn(async () => {
      throw localError(kind);
    }),
  });

afterEach(() => {
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("Agents list with the Studio bridge", () => {
  it("shows Studio's local agents labelled Local beside the hosted ones", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    renderAgents(<AgentsListPage />, { local });
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.result(request, { op: "list", agents: localList.agents }),
    });
    peer.hello();
    await waitFor(() =>
      expect(screen.getAllByTestId("agent-row")).toHaveLength(4),
    );
    const localRows = screen
      .getAllByTestId("agent-row")
      .filter((row) => row.getAttribute("data-source") === "local");
    expect(localRows).toHaveLength(2);
    localRows.forEach((row) =>
      expect(within(row).getByText("Local")).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("link", { name: supportTriage.name }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: researchAssistant.name }),
    ).toHaveAttribute("href", localRoute(researchAssistant));
  });

  it("mounts the hidden Studio frame while the page is open and removes it on leave", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    const { unmount } = renderAgents(<AgentsListPage />, { local });
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.result(request, { op: "list", agents: [] }),
    });
    peer.hello();
    await waitFor(() => expect(peer.requests.length).toBeGreaterThan(0));
    expect(bridgeFrames()).toHaveLength(1);
    unmount();
    expect(bridgeFrames()).toHaveLength(0);
  });

  it("holds the local client's frame for as long as it is open", () => {
    const release = vi.fn();
    const local = fakeLocal({ attach: vi.fn(() => release) });
    const { unmount } = renderAgents(<AgentsListPage />, { local });
    expect(local.attach).toHaveBeenCalledTimes(1);
    expect(release).not.toHaveBeenCalled();
    unmount();
    expect(release).toHaveBeenCalledTimes(1);
  });

  it("names this page's exact origin when Studio does not trust it", async () => {
    renderAgents(<AgentsListPage />, {
      local: failingLocal(LOCAL_PROBLEM.originRefused),
    });
    const status = await screen.findByTestId("source-status-local");
    const origin = window.location.origin;
    expect(status).toHaveTextContent(
      `This Studio server doesn't trust this page. Start Omega with --embed-origin ${origin} (omega dev or omega serve).`,
    );
    expect(within(status).getByTestId("local-embed-origin")).toHaveTextContent(
      new RegExp(`^${origin.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`),
    );
    expect(status).not.toHaveTextContent(/studio-embedders/);
    expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
  });

  it("says Studio is still connecting, with Retry", async () => {
    const user = userEvent.setup();
    const list = vi
      .fn()
      .mockRejectedValueOnce(localError(LOCAL_PROBLEM.notReady))
      .mockResolvedValue([nightlyReport]);
    const { local } = renderAgents(<AgentsListPage />, {
      local: fakeLocal({ list }),
    });
    const status = await screen.findByTestId("source-status-local");
    expect(
      within(status).getByText("Studio is still connecting"),
    ).toBeInTheDocument();
    await user.click(
      within(status).getByRole("button", { name: "Retry local agents" }),
    );
    await waitFor(() => expect(local.list).toHaveBeenCalledTimes(2));
    expect(
      await screen.findByRole("link", { name: nightlyReport.name }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("source-status-local")).not.toBeInTheDocument();
  });

  it("says that this Omega cannot share its agents, and leads to Studio", async () => {
    renderAgents(<AgentsListPage />, {
      local: failingLocal(LOCAL_PROBLEM.notShared),
    });
    const status = await screen.findByTestId("source-status-local");
    expect(status).toHaveTextContent(
      "This Omega version does not share its agents with this page yet. They are shown in Studio.",
    );
    expect(
      within(status).getByRole("link", { name: "Open Studio" }),
    ).toHaveAttribute("href", "/dashboard/studio");
    // Asking again takes as long and ends the same.
    expect(
      within(status).queryByRole("button", { name: "Retry local agents" }),
    ).toBeNull();
    expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
  });

  it("says it couldn't read local agents, with Retry", async () => {
    const user = userEvent.setup();
    const list = vi
      .fn()
      .mockRejectedValueOnce(localError(LOCAL_PROBLEM.unavailable))
      .mockResolvedValue([researchAssistant]);
    const { local } = renderAgents(<AgentsListPage />, {
      local: fakeLocal({ list }),
    });
    const status = await screen.findByTestId("source-status-local");
    expect(
      within(status).getByText("Couldn't read local agents"),
    ).toBeInTheDocument();
    await user.click(
      within(status).getByRole("button", { name: "Retry local agents" }),
    );
    await waitFor(() => expect(local.list).toHaveBeenCalledTimes(2));
    expect(
      await screen.findByRole("link", { name: researchAssistant.name }),
    ).toBeInTheDocument();
  });

  it("keeps the connect row when no Omega server is saved", async () => {
    const local = createLocalRegistry({ server: () => null });
    renderAgents(<AgentsListPage />, { local });
    const status = await screen.findByTestId("source-status-local");
    expect(
      within(status).getByText(
        "The agents of an Omega server on your computer are shown in Studio",
      ),
    ).toBeInTheDocument();
    expect(bridgeFrames()).toHaveLength(0);
  });
});

describe("Local agent record through the Studio bridge", () => {
  it("gets the agent by id through the Studio frame", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    renderAgents(<AgentRecordPage />, {
      local,
      route: localRoute(nightlyReport),
    });
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        request.op === "get"
          ? studio.result(request, { op: "get", agent: nightlyReport })
          : studio.result(request, { op: "list", agents: [] }),
    });
    peer.hello();
    expect(
      await screen.findByRole("heading", { name: nightlyReport.name }),
    ).toBeInTheDocument();
    const gets = peer.requests.filter((request) => request.op === "get");
    expect(gets[0].agentId).toBe(nightlyReport.id);
  });

  it("shows the not found state when Studio has no such agent", async () => {
    const local = createLocalRegistry({ server: () => STUDIO_URL });
    renderAgents(<AgentRecordPage />, {
      local,
      route: localRoute(nightlyReport),
    });
    const { peer } = await hiddenStudioPeer({
      respond: (request, studio) =>
        studio.refuse(request, "STUDIO_EMBED_AGENT_NOT_FOUND", {
          kind: "input",
        }),
    });
    peer.hello();
    expect(await screen.findByTestId("agent-not-found")).toBeInTheDocument();
  });

  it("names this page's origin when Studio does not trust it", async () => {
    renderAgents(<AgentRecordPage />, {
      local: failingLocal(LOCAL_PROBLEM.originRefused),
      route: localRoute(nightlyReport),
    });
    expect(
      await screen.findByText(
        `This Studio server doesn't trust this page. Start Omega with --embed-origin ${window.location.origin} (omega dev or omega serve).`,
        { exact: false },
      ),
    ).toBeInTheDocument();
  });

  it("leads to Studio when this Omega cannot share its agents", async () => {
    renderAgents(<AgentRecordPage />, {
      local: failingLocal(LOCAL_PROBLEM.notShared),
      route: localRoute(nightlyReport),
    });
    expect(
      await screen.findByText(/does not share its agents with this page yet/),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open Studio" })).toHaveAttribute(
      "href",
      "/dashboard/studio",
    );
  });

  it.each([
    { kind: LOCAL_PROBLEM.notReady, text: "Studio is still connecting" },
    { kind: LOCAL_PROBLEM.unavailable, text: "Couldn't read local agents" },
  ])("shows $text with Retry", async ({ kind, text }) => {
    const user = userEvent.setup();
    const get = vi
      .fn()
      .mockRejectedValueOnce(localError(kind))
      .mockResolvedValue(nightlyReport);
    renderAgents(<AgentRecordPage />, {
      local: fakeLocal({ get }),
      route: localRoute(nightlyReport),
    });
    expect(await screen.findByText(text)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      await screen.findByRole("heading", { name: nightlyReport.name }),
    ).toBeInTheDocument();
  });
});
