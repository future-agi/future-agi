import React from "react";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import CallExample from "../components/CallExample";
import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import DeploymentOverview from "../detail/DeploymentOverview";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const ENTRIES = [
  { name: "triage", kind: "workflow", a2aPath: "/a2a/triage" },
  { name: "batch", kind: "workflow", a2aPath: "/a2a/batch" },
];
const agent = (over) =>
  detailView({
    url: "https://greeter.agents.example.com/",
    urlReach: "network",
    urlNote: null,
    revisions: [
      revisionView(2, { status: "live", entries: ENTRIES }),
      revisionView(1, { entries: [{ name: "old", a2aPath: "/a2a/old" }] }),
    ],
    ...over,
  });
const call = (entry) =>
  [
    "curl -X POST 'https://greeter.agents.example.com/studio/v1/runs'",
    '  -H "Authorization: Bearer $ACCESS_TOKEN"',
    "  -H 'Content-Type: application/json'",
    `  -d '{"entry":"${entry}","input":{"message":"Hello"}}'`,
  ].join(" \\\n");

describe("An example call", () => {
  it("is on the overview, whole, with an entry of the revision that serves", async () => {
    renderDeployments(<DeploymentOverview deployment={agent()} />, {
      api: fakeApi(),
    });
    const card = within(screen.getByTestId("deployment-call-example"));
    expect(card.getByLabelText("example call").textContent).toBe(
      call("triage"),
    );
    await userEvent.click(card.getByRole("combobox", { name: "Entry" }));
    await userEvent.click(screen.getByRole("option", { name: "batch" }));
    expect(card.getByLabelText("example call").textContent).toBe(call("batch"));
  });

  it("is copied as it stands", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    renderDeployments(<CallExample deployment={agent()} />, {
      api: fakeApi(),
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Copy example call" }),
    );
    vi.unstubAllGlobals();
    expect(screen.getByLabelText("example call").textContent).toBe(
      call("triage"),
    );
  });

  it("says who can reach an address that only its own machine has", () => {
    renderDeployments(
      <CallExample
        deployment={agent({
          url: "http://127.0.0.1:55408",
          urlReach: "deployment-host",
          urlNote: "Reachable from the deployment host only.",
        })}
      />,
      { api: fakeApi() },
    );
    const card = screen.getByTestId("deployment-call-example");
    expect(card).toHaveTextContent("Reachable from the deployment host only.");
    expect(card).toHaveTextContent("'http://127.0.0.1:55408/studio/v1/runs'");
  });

  it.each([
    ["has no address", { url: null }],
    ["is paused", { suspended: { at: "2026-12-24T09:00:00Z" } }],
    ["has nothing live yet", { liveRevision: null, status: "building" }],
  ])("is not there for an agent that %s", (_, over) => {
    renderDeployments(<CallExample deployment={agent(over)} />, {
      api: fakeApi(),
    });
    expect(screen.queryByTestId("deployment-call-example")).toBeNull();
  });

  it("is the same in the settings, beside addresses that exist", async () => {
    renderDeployments(<DeploymentEnvSecretsPane deployment={agent()} />, {
      api: fakeApi(),
      route: `/dashboard/deployments/${ID}/settings?section=access`,
    });
    const card = await screen.findByTestId("settings-api-guides");
    expect(card).toHaveTextContent("/studio/v1/runs");
    for (const url of [
      "https://greeter.agents.example.com/mcp",
      "https://greeter.agents.example.com/metrics",
      "https://greeter.agents.example.com/a2a/triage/.well-known/agent-card.json",
      "https://greeter.agents.example.com/a2a/batch/.well-known/agent-card.json",
    ])
      expect(within(card).getByText(url)).toBeInTheDocument();
    // Both answer 404 on every agent.
    expect(card).not.toHaveTextContent(/\/invoke|agent\.json/);
  });
});
