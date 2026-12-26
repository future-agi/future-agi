import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";
import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createHostedAgentsApi } from "../api/hostedAgentsApi";
import {
  NOW,
  disconnectedLocal,
  fakeHosted,
  fakeLocal,
  invoiceReader,
  localError,
  nightlyReport,
  researchAssistant,
  supportTriage,
  unavailableError,
} from "./fixtures/agentRegistry";
import { renderAgents } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const { default: AgentsListPage } = await import("../AgentsListPage");

const HEADERS = [
  "Name",
  "Source",
  "Type",
  "Owner",
  "Environments",
  "Runs (24 h)",
  "Failed (24 h)",
  "Estimated spend (24 h)",
  "Last run",
];

const rowOf = (name) =>
  screen
    .getAllByTestId("agent-row")
    .find((row) => within(row).queryByRole("link", { name }));

beforeEach(() => {
  vi.spyOn(Date, "now").mockReturnValue(NOW);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("Agents list page", () => {
  it("shows the Agents frame heading", async () => {
    renderAgents(<AgentsListPage />);
    expect(
      await screen.findByRole("heading", { level: 1, name: "Agents" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("omega-tab-agents")).toBeInTheDocument();
    expect(
      screen.getByText(
        "The agents of this workspace, with their environments and the last day of runs.",
      ),
    ).toBeInTheDocument();
  });

  it("renders the table with the exact column headers", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    const table = screen.getByRole("table", { name: "Agents" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((header) => header.textContent);
    expect(headers).toEqual(HEADERS);
  });

  it("lists hosted and local agents newest updated first", async () => {
    renderAgents(<AgentsListPage />);
    const rows = await screen.findAllByTestId("agent-row");
    expect(rows).toHaveLength(4);
    const names = rows.map(
      (row) => within(row).getAllByRole("link")[0].textContent,
    );
    expect(names).toEqual([
      "support-triage",
      "research-assistant",
      "invoice-reader",
      "nightly-report",
    ]);
    expect(rows.map((row) => row.getAttribute("data-source"))).toEqual([
      "hosted",
      "local",
      "hosted",
      "local",
    ]);
  });

  it("shows every cell of the support-triage row", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    const row = within(rowOf("support-triage"));
    expect(row.getByText("Hosted")).toBeInTheDocument();
    expect(row.getByText("Workflow")).toBeInTheDocument();
    expect(row.getByText("Priya Shah")).toBeInTheDocument();
    expect(row.getByText("staging · Deploying")).toBeInTheDocument();
    expect(row.getByText("prod · Live")).toBeInTheDocument();
    expect(row.getByText("1,240")).toBeInTheDocument();
    expect(row.getByText("18")).toBeInTheDocument();
    expect(row.getByText("$3.42 est.")).toBeInTheDocument();
    expect(row.getByText("4 min ago")).toBeInTheDocument();
  });

  it("shows every cell of the nightly-report row", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    const row = within(rowOf("nightly-report"));
    expect(row.getByText("Local")).toBeInTheDocument();
    expect(row.getByText("Script")).toBeInTheDocument();
    expect(row.getByText("No owner")).toBeInTheDocument();
    expect(row.getAllByText("0")).toHaveLength(2);
    expect(row.getByText("—")).toBeInTheDocument();
    expect(row.getByText("Never")).toBeInTheDocument();
  });

  it("links names to the hosted and local agent pages", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    expect(
      screen.getByRole("link", { name: "support-triage" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/deployments/agents/hosted/${supportTriage.id}`,
    );
    expect(
      screen.getByRole("link", { name: "invoice-reader" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/deployments/agents/hosted/${invoiceReader.id}`,
    );
    expect(
      screen.getByRole("link", { name: "research-assistant" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/deployments/agents/local/${researchAssistant.id}`,
    );
    expect(
      screen.getByRole("link", { name: "nightly-report" }),
    ).toHaveAttribute(
      "href",
      `/dashboard/deployments/agents/local/${nightlyReport.id}`,
    );
  });

  it("shows the owner, an Observe environment and a missing spend for invoice-reader", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    const row = within(rowOf("invoice-reader"));
    expect(row.getByText("No owner")).toBeInTheDocument();
    expect(row.getByText("Graph")).toBeInTheDocument();
    expect(row.getByText("dev · Live")).toBeInTheDocument();
    expect(row.getByText("prod · Failed")).toBeInTheDocument();
    expect(row.getByText("—")).toBeInTheDocument();
    expect(row.getByText("2 h ago")).toBeInTheDocument();
  });

  it("has no spend column while no agent in the list can report a spend", async () => {
    renderAgents(<AgentsListPage />, {
      hosted: fakeHosted({ list: vi.fn(async () => [invoiceReader]) }),
      local: fakeLocal({ list: vi.fn(async () => []) }),
    });
    const row = await screen.findByTestId("agent-row");
    const headers = screen
      .getAllByRole("columnheader")
      .map((header) => header.textContent);
    expect(headers).toEqual(
      HEADERS.filter((name) => name !== "Estimated spend (24 h)"),
    );
    expect(within(row).getAllByRole("cell")).toHaveLength(headers.length);
    expect(within(row).queryByText("—")).not.toBeInTheDocument();
  });

  it("shows the local source chip and environment for research-assistant", async () => {
    renderAgents(<AgentsListPage />);
    await screen.findAllByTestId("agent-row");
    const row = within(rowOf("research-assistant"));
    expect(row.getByText("Local")).toBeInTheDocument();
    expect(row.getByText("Ana Ruiz (git)")).toBeInTheDocument();
    expect(row.getByText("$0.11 est.")).toBeInTheDocument();
    expect(row.getByText("25 min ago")).toBeInTheDocument();
  });

  describe("filters", () => {
    it("filters by type and keeps it in the URL", async () => {
      const user = userEvent.setup();
      const { hosted, local } = renderAgents(<AgentsListPage />);
      await screen.findAllByTestId("agent-row");
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Type" }),
        "Graph",
      );
      await waitFor(() => {
        expect(hosted.list).toHaveBeenCalledWith(
          expect.objectContaining({ type: "graph" }),
          expect.anything(),
        );
      });
      expect(local.list).toHaveBeenCalledWith(
        expect.objectContaining({ type: "graph" }),
        expect.anything(),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/deployments/agents?type=graph",
      );
    });

    it("filters by owner No owner and keeps it in the URL", async () => {
      const user = userEvent.setup();
      const { hosted, local } = renderAgents(<AgentsListPage />);
      await screen.findAllByTestId("agent-row");
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Owner" }),
        "No owner",
      );
      await waitFor(() => {
        expect(hosted.list).toHaveBeenCalledWith(
          expect.objectContaining({ owner: "none" }),
          expect.anything(),
        );
      });
      expect(local.list).toHaveBeenCalledWith(
        expect.objectContaining({ owner: "none" }),
        expect.anything(),
      );
      expect(screen.getByTestId("location")).toHaveTextContent("owner=none");
    });

    it("filters by status Failed and keeps it in the URL", async () => {
      const user = userEvent.setup();
      const { hosted, local } = renderAgents(<AgentsListPage />);
      await screen.findAllByTestId("agent-row");
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Status" }),
        "Failed",
      );
      await waitFor(() => {
        expect(hosted.list).toHaveBeenCalledWith(
          expect.objectContaining({ status: "failed" }),
          expect.anything(),
        );
      });
      expect(local.list).toHaveBeenCalledWith(
        expect.objectContaining({ status: "failed" }),
        expect.anything(),
      );
      expect(screen.getByTestId("location")).toHaveTextContent("status=failed");
    });

    it("offers the owners of the loaded rows and the fixed type and status options", async () => {
      renderAgents(<AgentsListPage />);
      await screen.findAllByTestId("agent-row");
      const options = (name) =>
        within(screen.getByRole("combobox", { name }))
          .getAllByRole("option")
          .map((option) => option.textContent);
      expect(options("Owner")).toEqual([
        "All owners",
        "No owner",
        "Ana Ruiz (git)",
        "Priya Shah",
      ]);
      expect(options("Type")).toEqual([
        "All types",
        "Workflow",
        "Chat",
        "Graph",
        "Script",
        "Other",
      ]);
      expect(options("Status")).toEqual([
        "All statuses",
        "Live",
        "Stopped",
        "Deploying",
        "Failed",
        "None",
      ]);
    });

    it("starts from the filters in the URL", async () => {
      const { hosted } = renderAgents(<AgentsListPage />, {
        route: "/dashboard/deployments/agents?type=graph",
      });
      await waitFor(() => expect(hosted.list).toHaveBeenCalled());
      expect(hosted.list).toHaveBeenCalledWith(
        expect.objectContaining({ type: "graph" }),
        expect.anything(),
      );
      expect(screen.getByRole("combobox", { name: "Type" })).toHaveValue(
        "graph",
      );
    });

    it("sends the type filter to the gateway as a query string", async () => {
      const fetchImpl = vi.fn(
        async () =>
          new Response(JSON.stringify({ agents: [] }), {
            status: 200,
            headers: { "content-type": "application/json" },
          }),
      );
      const client = createOmegaClient({
        basePath: "/omega/api",
        fetchImpl,
        mintAssertion: async () => ({ token: "t" }),
      });
      const hosted = createHostedAgentsApi({ omegaJson: client.omegaJson });
      const user = userEvent.setup();
      renderAgents(<AgentsListPage />, { hosted });
      await waitFor(() => expect(fetchImpl).toHaveBeenCalled());
      await user.selectOptions(
        screen.getByRole("combobox", { name: "Type" }),
        "Graph",
      );
      await waitFor(() => {
        expect(fetchImpl.mock.calls.map(([url]) => String(url))).toContain(
          "/omega/api/workspace/agents?type=graph",
        );
      });
    });
  });

  describe("empty states", () => {
    it("invites a first deployment when there are no agents", async () => {
      const user = userEvent.setup();
      renderAgents(<AgentsListPage />, {
        hosted: fakeHosted({ list: vi.fn(async () => []) }),
        local: fakeLocal({ list: vi.fn(async () => []) }),
      });
      const panel = await screen.findByTestId("agents-empty");
      expect(within(panel).getByText("No agents yet.")).toBeInTheDocument();
      expect(
        within(panel).getByText(
          "Agents appear here when you deploy a project or run one with Omega.",
        ),
      ).toBeInTheDocument();
      await user.click(
        within(panel).getByRole("button", { name: "New deployment" }),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/deployments/new",
      );
    });

    it("does not invite a first deployment when the hosted list was refused", async () => {
      renderAgents(<AgentsListPage />, {
        hosted: fakeHosted({
          list: vi.fn(async () => {
            throw new OmegaError({ state: OMEGA_STATE.REFUSED, status: 403 });
          }),
        }),
        local: disconnectedLocal(),
      });
      const status = await screen.findByTestId(
        "source-status-hosted",
        {},
        { timeout: 8000 },
      );
      expect(
        within(status).getByRole("button", { name: "Retry hosted agents" }),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("agents-empty")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "New deployment" }),
      ).not.toBeInTheDocument();
    });

    it("offers Clear filters when a filter matches nothing", async () => {
      const user = userEvent.setup();
      renderAgents(<AgentsListPage />, {
        hosted: fakeHosted({ list: vi.fn(async () => []) }),
        local: fakeLocal({ list: vi.fn(async () => []) }),
        route: "/dashboard/deployments/agents?type=graph",
      });
      const panel = await screen.findByTestId("agents-filtered-empty");
      expect(
        within(panel).getByText("No agents match these filters."),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("agents-empty")).not.toBeInTheDocument();
      await user.click(
        within(panel).getByRole("button", { name: "Clear filters" }),
      );
      await waitFor(() => {
        expect(screen.getByTestId("location")).toHaveTextContent(
          /^\/dashboard\/deployments\/agents$/,
        );
      });
    });
  });

  describe("one source failing", () => {
    it("shows a retry row for hosted and keeps the local rows", async () => {
      const user = userEvent.setup();
      const list = vi.fn().mockRejectedValue(unavailableError());
      const { hosted } = renderAgents(<AgentsListPage />, {
        hosted: fakeHosted({ list }),
      });
      // An unavailable gateway is retried twice, as every Deployments read is
      // (retryRead), before the row says so.
      const status = await screen.findByTestId(
        "source-status-hosted",
        {},
        { timeout: 8000 },
      );
      expect(
        within(status).getByText("Hosted agents couldn't load."),
      ).toBeInTheDocument();
      expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
      expect(
        screen.getByRole("link", { name: "research-assistant" }),
      ).toBeInTheDocument();
      const calls = hosted.list.mock.calls.length;
      list.mockResolvedValue([supportTriage, invoiceReader]);
      await user.click(
        within(status).getByRole("button", { name: "Retry hosted agents" }),
      );
      await waitFor(() =>
        expect(hosted.list.mock.calls.length).toBeGreaterThan(calls),
      );
      expect(
        await screen.findByRole("link", { name: "support-triage" }),
      ).toBeInTheDocument();
      expect(screen.getAllByTestId("agent-row")).toHaveLength(4);
      expect(
        screen.queryByTestId("source-status-hosted"),
      ).not.toBeInTheDocument();
    });

    it("shows a retry row for local and keeps the hosted rows", async () => {
      const user = userEvent.setup();
      const list = vi
        .fn()
        .mockRejectedValueOnce(localError("failed", 500))
        .mockResolvedValue([researchAssistant, nightlyReport]);
      const { local, hosted } = renderAgents(<AgentsListPage />, {
        local: fakeLocal({ list }),
      });
      const status = await screen.findByTestId("source-status-local");
      expect(
        within(status).getByText("Local agents couldn't load."),
      ).toBeInTheDocument();
      expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
      const hostedCalls = hosted.list.mock.calls.length;
      await user.click(
        within(status).getByRole("button", { name: "Retry local agents" }),
      );
      await waitFor(() => expect(local.list).toHaveBeenCalledTimes(2));
      expect(
        await screen.findByRole("link", { name: "nightly-report" }),
      ).toBeInTheDocument();
      expect(hosted.list.mock.calls.length).toBe(hostedCalls);
    });
  });

  describe("local server not usable", () => {
    it("leads to Studio when none is connected", async () => {
      renderAgents(<AgentsListPage />, { local: disconnectedLocal() });
      const status = await screen.findByTestId("source-status-local");
      expect(
        within(status).getByText(
          "The agents of an Omega server on your computer are shown in Studio",
        ),
      ).toBeInTheDocument();
      expect(
        within(status).getByRole("link", { name: "Open Studio" }),
      ).toHaveAttribute("href", "/dashboard/studio");
      expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
      expect(
        screen.getByRole("link", { name: "support-triage" }),
      ).toBeInTheDocument();
    });

    it("asks to connect the server in Studio when it needs Studio", async () => {
      renderAgents(<AgentsListPage />, {
        local: fakeLocal({
          list: vi.fn(async () => {
            throw localError("needs-studio", 401);
          }),
        }),
      });
      const status = await screen.findByTestId("source-status-local");
      expect(
        within(status).getByText(
          "Local agents need the server connected in Studio",
        ),
      ).toBeInTheDocument();
      expect(
        within(status).getByRole("link", { name: "Open Studio" }),
      ).toHaveAttribute("href", "/dashboard/studio");
      expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
    });
  });

  describe("phone layout", () => {
    let original;
    beforeEach(() => {
      original = window.matchMedia;
      window.matchMedia = (query) => ({
        matches: /max-width/.test(query),
        media: query,
        onchange: null,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        dispatchEvent: () => false,
      });
    });
    afterEach(() => {
      window.matchMedia = original;
    });

    it("shows agent cards instead of the table", async () => {
      renderAgents(<AgentsListPage />);
      const cards = await screen.findAllByTestId("agent-card");
      expect(cards).toHaveLength(4);
      expect(screen.queryByRole("table")).not.toBeInTheDocument();
      expect(
        within(cards[0]).getByRole("link", { name: "support-triage" }),
      ).toHaveAttribute(
        "href",
        `/dashboard/deployments/agents/hosted/${supportTriage.id}`,
      );
      expect(within(cards[0]).getByText("Runs (24 h)")).toBeInTheDocument();
      expect(within(cards[0]).getByText("1,240")).toBeInTheDocument();
    });

    it("has no spend line on the card of an agent that cannot report one", async () => {
      renderAgents(<AgentsListPage />, {
        hosted: fakeHosted({ list: vi.fn(async () => [invoiceReader]) }),
        local: fakeLocal({ list: vi.fn(async () => []) }),
      });
      const card = await screen.findByTestId("agent-card");
      expect(card).toHaveTextContent("Runs (24 h)");
      expect(card).not.toHaveTextContent(/spend/i);
    });
  });
});
