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
    expect(writeText).toHaveBeenCalledTimes(1);
    expect(writeText).toHaveBeenCalledWith(call("triage"));
  });

  // Its answer to a call with the token alone is 401.
  it("has the second header for a project with a sign-in of its own", () => {
    const revisions = (customAuth) => [
      revisionView(2, { status: "live", entries: ENTRIES, customAuth }),
    ];
    const { unmount } = renderDeployments(
      <CallExample deployment={agent({ revisions: revisions({ declared: true }) })} />,
      { api: fakeApi() },
    );
    const card = screen.getByTestId("deployment-call-example");
    expect(card).toHaveTextContent("put what it asks for into PROJECT_SIGN_IN");
    expect(within(card).getByLabelText("example call").textContent).toContain(
      '  -H "X-Omega-Project-Authorization: $PROJECT_SIGN_IN" \\\n',
    );
    unmount();
    for (const customAuth of [{ declared: false }, undefined]) {
      const view = renderDeployments(
        <CallExample deployment={agent({ revisions: revisions(customAuth) })} />,
        { api: fakeApi() },
      );
      expect(
        screen.getByTestId("deployment-call-example"),
      ).not.toHaveTextContent(/sign-in of its own|PROJECT_SIGN_IN/);
      view.unmount();
    }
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
    // Access keys work only at a public address.
    expect(card).not.toHaveTextContent("access keys");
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

  it("is not offered in the settings while the agent answers no calls", async () => {
    renderDeployments(
      <DeploymentEnvSecretsPane
        deployment={agent({ suspended: { at: "2026-12-24T09:00:00Z" } })}
      />,
      {
        api: fakeApi(),
        route: `/dashboard/deployments/${ID}/settings?section=access`,
      },
    );
    const card = await screen.findByTestId("settings-api-guides");
    expect(card).toHaveTextContent(
      "It answers no calls now. An example call shows here while it runs.",
    );
    expect(card).not.toHaveTextContent("curl");
  });
});
