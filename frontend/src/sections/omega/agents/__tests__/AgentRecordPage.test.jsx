import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { LOCAL_PROBLEM } from "../api/localRegistry";
import {
  DEPLOYMENT_OBSERVE_PROJECT_ID,
  HOSTED_DEPLOYMENT_ID,
  NOW,
  OBSERVE_PROJECT_ID,
  STAGING_DEPLOYMENT_ID,
  disconnectedLocal,
  fakeDeployments,
  fakeHosted,
  fakeLocal,
  hostedList,
  localError,
  localList,
  notFoundError,
} from "./fixtures/agentRegistry";
import { renderAgents } from "./helpers";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const { default: AgentRecordPage } = await import("../AgentRecordPage");

const [supportTriage, invoiceReader] = hostedList.agents;
const [researchAssistant] = localList.agents;

const hostedRoute = (agent) =>
  `/dashboard/deployments/agents/hosted/${agent.id}`;
const localRoute = (agent) => `/dashboard/deployments/agents/local/${agent.id}`;

const renderRecord = (route, options = {}) =>
  renderAgents(<AgentRecordPage />, { route, ...options });

describe("AgentRecordPage", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(NOW);
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe("hosted record", () => {
    it("shows the agent name as the page heading and fetches the hosted agent", async () => {
      const { hosted } = renderRecord(hostedRoute(supportTriage));
      expect(
        await screen.findByRole("heading", {
          level: 1,
          name: "support-triage",
        }),
      ).toBeInTheDocument();
      expect(hosted.get.mock.calls.map((call) => call[0])).toContain(
        supportTriage.id,
      );
    });

    it("shows the header items for the agent", async () => {
      renderRecord(hostedRoute(supportTriage));
      const header = await screen.findByTestId("agent-header");
      expect(within(header).getByText(supportTriage.id)).toBeInTheDocument();
      expect(within(header).getByText("Priya Shah")).toBeInTheDocument();
      expect(within(header).getByText("Workflow")).toBeInTheDocument();
      expect(within(header).getByText("support-bot")).toBeInTheDocument();
      expect(within(header).getByText("Hosted")).toBeInTheDocument();
    });

    it("copies the agent id with the copy button", async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      const user = userEvent.setup();
      // userEvent.setup replaces navigator.clipboard; re-stub afterwards.
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      renderRecord(hostedRoute(supportTriage));
      await user.click(
        await screen.findByRole("button", { name: "Copy agent id" }),
      );
      expect(writeText).toHaveBeenCalledWith(supportTriage.id);
    });

    it("lists the environments in order with their statuses", async () => {
      renderRecord(hostedRoute(supportTriage));
      const table = await screen.findByRole("table", { name: "Environments" });
      ["Environment", "Status", "Deployment", "Source"].forEach((name) =>
        expect(
          within(table).getByRole("columnheader", { name }),
        ).toBeInTheDocument(),
      );
      const rows = within(table)
        .getAllByRole("row")
        .filter((row) => row.dataset.testid?.startsWith("env-row-"));
      expect(rows.map((row) => row.dataset.testid)).toEqual([
        "env-row-local",
        "env-row-dev",
        "env-row-staging",
        "env-row-prod",
      ]);
      expect(within(rows[0]).getByText("None")).toBeInTheDocument();
      expect(within(rows[1]).getByText("None")).toBeInTheDocument();
      expect(within(rows[2]).getByText("Deploying")).toBeInTheDocument();
      expect(within(rows[3]).getByText("Live")).toBeInTheDocument();
    });

    it("links the prod and staging deployments to their pages", async () => {
      renderRecord(hostedRoute(supportTriage));
      const prod = await screen.findByTestId("env-row-prod");
      expect(
        within(prod).getByRole("link", { name: HOSTED_DEPLOYMENT_ID }),
      ).toHaveAttribute(
        "href",
        `/dashboard/deployments/${HOSTED_DEPLOYMENT_ID}`,
      );
      const staging = screen.getByTestId("env-row-staging");
      expect(
        within(staging).getByRole("link", { name: STAGING_DEPLOYMENT_ID }),
      ).toHaveAttribute(
        "href",
        `/dashboard/deployments/${STAGING_DEPLOYMENT_ID}`,
      );
    });

    it("shows a hosted deployment that is not a deployment id as text without a link", async () => {
      const hosted = fakeHosted({
        get: vi.fn(async () => ({
          ...supportTriage,
          environments: supportTriage.environments.map((environment) =>
            environment.name === "prod"
              ? { ...environment, deployment: "greeter" }
              : environment,
          ),
        })),
      });
      renderRecord(hostedRoute(supportTriage), { hosted });
      const prod = await screen.findByTestId("env-row-prod");
      expect(within(prod).getByText("greeter")).toBeInTheDocument();
      expect(within(prod).queryByRole("link")).not.toBeInTheDocument();
    });

    it("shows the activity tiles", async () => {
      renderRecord(hostedRoute(supportTriage));
      expect(
        await screen.findByRole("heading", {
          level: 2,
          name: "Activity (24 h)",
        }),
      ).toBeInTheDocument();
      const tile = (id, label, value) => {
        const element = screen.getByTestId(id);
        expect(within(element).getByText(label)).toBeInTheDocument();
        expect(within(element).getByText(value)).toBeInTheDocument();
      };
      tile("activity-runs", "Runs", "1,240");
      tile("activity-failed", "Failed", "18");
      tile("activity-failure-rate", "Failure rate", "1.5%");
      tile("activity-spend", "Estimated spend", "$3.42 est.");
      tile("activity-last-run", "Last run", "4 min ago");
    });

    it("links to the traces of a linked hosted deployment in Observe", async () => {
      const { deployments } = renderRecord(hostedRoute(supportTriage));
      expect(
        await screen.findByRole("heading", { level: 2, name: "Recent runs" }),
      ).toBeInTheDocument();
      const link = await screen.findByRole("link", {
        name: "Open traces for prod",
      });
      expect(link.getAttribute("href")).toMatch(
        new RegExp(`^/dashboard/observe/${DEPLOYMENT_OBSERVE_PROJECT_ID}`),
      );
      expect(deployments.get.mock.calls.map((call) => call[0])).toContain(
        HOSTED_DEPLOYMENT_ID,
      );
    });

    it("says traces are not linked when the deployment has no Observe project", async () => {
      const deployments = fakeDeployments({
        get: vi.fn(async (id) => ({ id, observe: null })),
      });
      renderRecord(hostedRoute(supportTriage), { deployments });
      const prod = await screen.findByTestId("traces-prod");
      await waitFor(() =>
        expect(
          within(prod).getByText(
            "No Observe project is linked to this environment.",
          ),
        ).toBeInTheDocument(),
      );
      expect(
        screen.queryByRole("link", { name: "Open traces for prod" }),
      ).not.toBeInTheDocument();
    });
  });

  describe("hosted record with an Observe environment", () => {
    it("links the dev environment to its Observe project", async () => {
      renderRecord(hostedRoute(invoiceReader));
      const dev = await screen.findByTestId("env-row-dev");
      expect(
        within(dev).getByRole("link", { name: "Observe project" }),
      ).toHaveAttribute("href", `/dashboard/observe/${OBSERVE_PROJECT_ID}`);
      expect(within(dev).getByText("Observe")).toBeInTheDocument();
    });

    it("shows no owner, no spend tile and the failure rate", async () => {
      renderRecord(hostedRoute(invoiceReader));
      const header = await screen.findByTestId("agent-header");
      expect(within(header).getByText("No owner")).toBeInTheDocument();
      expect(screen.queryByTestId("activity-spend")).not.toBeInTheDocument();
      expect(
        within(screen.getByTestId("activity-failure-rate")).getByText("30%"),
      ).toBeInTheDocument();
    });

    it("links the dev traces to the Observe project", async () => {
      renderRecord(hostedRoute(invoiceReader));
      expect(
        await screen.findByRole("link", { name: "Open traces for dev" }),
      ).toHaveAttribute("href", `/dashboard/observe/${OBSERVE_PROJECT_ID}`);
    });

    it("renders a newly created agent with project '' and observeProjectId (string|null) on every environment", async () => {
      const created = {
        ...invoiceReader,
        project: "",
      };
      const hosted = fakeHosted({ get: vi.fn(async () => created) });
      renderRecord(hostedRoute(created), { hosted });
      const header = await screen.findByTestId("agent-header");
      expect(within(header).getByText("—")).toBeInTheDocument();
      const dev = screen.getByTestId("env-row-dev");
      expect(
        within(dev).getByRole("link", { name: "Observe project" }),
      ).toHaveAttribute("href", `/dashboard/observe/${OBSERVE_PROJECT_ID}`);
    });
  });

  describe("local record", () => {
    it("fetches the local agent and shows its source", async () => {
      const { local } = renderRecord(localRoute(researchAssistant));
      expect(
        await screen.findByRole("heading", {
          level: 1,
          name: "research-assistant",
        }),
      ).toBeInTheDocument();
      expect(local.get.mock.calls.map((call) => call[0])).toContain(
        researchAssistant.id,
      );
      const header = screen.getByTestId("agent-header");
      expect(within(header).getByText("Local")).toBeInTheDocument();
    });

    it("shows the local environment with a link to Studio", async () => {
      renderRecord(localRoute(researchAssistant));
      const row = await screen.findByTestId("env-row-local");
      expect(within(row).getByText("research-assistant")).toBeInTheDocument();
      expect(
        within(row).getByRole("link", { name: "Open in Studio" }),
      ).toHaveAttribute("href", "/dashboard/studio");
      expect(within(row).getByText("Local Docker")).toBeInTheDocument();
    });

    it("lists the recent runs of the local agent", async () => {
      const { local } = renderRecord(localRoute(researchAssistant));
      const table = await screen.findByRole("table", { name: "Recent runs" });
      ["Run", "Entry", "Status", "Started"].forEach((name) =>
        expect(
          within(table).getByRole("columnheader", { name }),
        ).toBeInTheDocument(),
      );
      await waitFor(() =>
        expect(screen.getAllByTestId("run-row")).toHaveLength(2),
      );
      expect(local.runs.mock.calls.map((call) => call[0])).toContain(
        researchAssistant.id,
      );
    });

    it("says there are no runs when the agent has none", async () => {
      const local = fakeLocal({ runs: vi.fn(async () => []) });
      renderRecord(localRoute(researchAssistant), { local });
      expect(
        await screen.findByText("No runs for this agent yet."),
      ).toBeInTheDocument();
    });

    it("asks to connect Studio when runs need the server in Studio", async () => {
      const local = fakeLocal({
        runs: vi.fn(async () => {
          throw localError(LOCAL_PROBLEM.needsStudio);
        }),
      });
      renderRecord(localRoute(researchAssistant), { local });
      expect(
        await screen.findByText(
          "Local agents need the server connected in Studio",
        ),
      ).toBeInTheDocument();
    });
  });

  describe("not found and unavailable", () => {
    it("shows the not found panel when the hosted agent is gone and goes back to Agents", async () => {
      const hosted = fakeHosted({
        get: vi.fn(async () => {
          throw notFoundError();
        }),
      });
      renderRecord(hostedRoute(supportTriage), { hosted });
      const panel = await screen.findByTestId("agent-not-found");
      expect(
        within(panel).getByText("This agent no longer exists"),
      ).toBeInTheDocument();
      await userEvent.click(
        within(panel).getByRole("button", { name: "Back to Agents" }),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/dashboard\/deployments\/agents$/,
      );
    });

    it("shows the not found panel for an unknown local agent", async () => {
      renderRecord("/dashboard/deployments/agents/local/agt_unknown");
      const panel = await screen.findByTestId("agent-not-found");
      expect(
        within(panel).getByText("This agent no longer exists"),
      ).toBeInTheDocument();
      await userEvent.click(
        within(panel).getByRole("button", { name: "Back to Agents" }),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/dashboard\/deployments\/agents$/,
      );
    });

    it("shows the not found panel for an unknown source", async () => {
      const { hosted, local } = renderRecord(
        "/dashboard/deployments/agents/elsewhere/x",
      );
      const panel = await screen.findByTestId("agent-not-found");
      expect(
        within(panel).getByText("This agent no longer exists"),
      ).toBeInTheDocument();
      expect(hosted.get).not.toHaveBeenCalled();
      expect(local.get).not.toHaveBeenCalled();
      await userEvent.click(
        within(panel).getByRole("button", { name: "Back to Agents" }),
      );
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/dashboard\/deployments\/agents$/,
      );
    });

    it("leads to Studio when no local server is connected", async () => {
      renderRecord(localRoute(researchAssistant), {
        local: disconnectedLocal(),
      });
      expect(
        await screen.findByText(
          "The agents of an Omega server on your computer are shown in Studio",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Open Studio" })).toHaveAttribute(
        "href",
        "/dashboard/studio",
      );
    });
  });
});
