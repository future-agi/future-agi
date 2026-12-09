import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";

import { AgentsApiProvider } from "src/sections/omega/agents/api/AgentsApiContext";
import { agentPath } from "src/sections/omega/agents/lib/links";
import {
  fakeHosted,
  hostedList,
  notFoundError,
} from "src/sections/omega/agents/__tests__/fixtures/agentRegistry";

import { resetAccessTokensForTests } from "../lib/accessTokens";
import { deploymentPath } from "../lib/links";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

// The Observe traces grid is its own surface and heavy to load.
vi.mock("src/sections/projects/LLMTracing/TraceGrid", () => ({
  default: () => null,
}));

const { default: DeploymentDetailPage } = await import(
  "../DeploymentDetailPage"
);

const [supportTriage] = hostedList.agents;
const LINK = "Agent: support-triage · prod";

function renderPage({
  hosted = fakeHosted(),
  route = deploymentPath(ID),
} = {}) {
  // No Observe relay: the Runs tab asks for no metrics, only the registry.
  const api = fakeApi({
    get: vi.fn(async () => detailView({ observe: null })),
  });
  renderDeployments(
    <AgentsApiProvider hosted={hosted}>
      <DeploymentDetailPage />
    </AgentsApiProvider>,
    { api, route },
  );
  return hosted;
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  resetAccessTokensForTests();
});

describe("the agent cross-link in the deployment header", () => {
  it("names the agent and environment that point at this deployment and opens the agent's record", async () => {
    renderPage();
    const link = await screen.findByRole("link", { name: LINK });
    expect(link).toHaveAttribute("href", agentPath("hosted", supportTriage.id));
    expect(link).toHaveTextContent("Agent: support-triage · prod");
  });

  it("is absent when no agent environment points at this deployment", async () => {
    const hosted = fakeHosted({
      list: vi.fn(async () => [
        {
          ...supportTriage,
          environments: supportTriage.environments.map((env) => ({
            ...env,
            deployment:
              env.deployment === ID ? "dep-ffffffffffffffff" : env.deployment,
          })),
        },
      ]),
    });
    renderPage({ hosted });
    await screen.findByTestId("deployment-status");
    await waitFor(() => expect(hosted.list).toHaveBeenCalled());
    await settle();
    expect(screen.queryByRole("link", { name: /^Agent: / })).toBeNull();
  });

  it("is absent, with no error shown, when the registry request fails", async () => {
    const hosted = fakeHosted({
      list: vi.fn(async () => {
        throw notFoundError();
      }),
    });
    renderPage({ hosted });
    await screen.findByTestId("deployment-status");
    await waitFor(() => expect(hosted.list).toHaveBeenCalled());
    await settle();
    expect(screen.queryByRole("link", { name: /^Agent: / })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the agent cross-link on the Runs tab", () => {
  it("shows the same link in the tab, besides the header's, with the same destination", async () => {
    renderPage({ route: deploymentPath(ID, "runs") });
    const panel = await screen.findByTestId("panel-runs");
    const inTab = await within(panel).findByRole("link", { name: LINK });
    expect(inTab).toHaveAttribute(
      "href",
      agentPath("hosted", supportTriage.id),
    );
    expect(screen.getAllByRole("link", { name: LINK })).toHaveLength(2);
  });

  it("is absent from the tab when no agent environment points at this deployment", async () => {
    const hosted = fakeHosted({ list: vi.fn(async () => []) });
    renderPage({ hosted, route: deploymentPath(ID, "runs") });
    const panel = await screen.findByTestId("panel-runs");
    await waitFor(() => expect(hosted.list).toHaveBeenCalled());
    await settle();
    expect(within(panel).queryByRole("link", { name: /^Agent: / })).toBeNull();
  });

  it("is absent from the tab when the registry request fails", async () => {
    const hosted = fakeHosted({
      list: vi.fn(async () => {
        throw notFoundError();
      }),
    });
    renderPage({ hosted, route: deploymentPath(ID, "runs") });
    const panel = await screen.findByTestId("panel-runs");
    await waitFor(() => expect(hosted.list).toHaveBeenCalled());
    await settle();
    expect(within(panel).queryByRole("link", { name: /^Agent: / })).toBeNull();
  });
});

describe("the hosted agents request", () => {
  it("is made once for the header and the Runs tab together", async () => {
    const hosted = renderPage({ route: deploymentPath(ID, "runs") });
    await waitFor(() =>
      expect(screen.getAllByRole("link", { name: LINK })).toHaveLength(2),
    );
    await settle();
    expect(hosted.list).toHaveBeenCalledTimes(1);
    expect(hosted.get).not.toHaveBeenCalled();
  });
});

describe("the hosted agents request when the registry refuses", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("is not made again after 30 s, and no link or error shows", async () => {
    const hosted = fakeHosted({
      list: vi.fn(async () => {
        throw new OmegaError({
          state: OMEGA_STATE.REFUSED,
          status: 403,
          code: "forbidden",
        });
      }),
    });
    renderPage({ hosted });
    await screen.findByTestId("deployment-status");
    await waitFor(() => expect(hosted.list).toHaveBeenCalledTimes(1));
    await vi.advanceTimersByTimeAsync(95_000);
    expect(hosted.list).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("link", { name: /^Agent: / })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the agent cross-link's text and layout", () => {
  const named = (name) =>
    fakeHosted({
      list: vi.fn(async () => [{ ...supportTriage, name }]),
    });

  it("shows an agent name that contains markup as literal text", async () => {
    renderPage({ hosted: named("<b>x</b>") });
    const link = await screen.findByRole("link", {
      name: "Agent: <b>x</b> · prod",
    });
    expect(link).toHaveTextContent("Agent: <b>x</b> · prod");
    expect(link.querySelector("b")).toBeNull();
  });

  it("wraps a long name instead of overflowing", async () => {
    renderPage({ hosted: named("a".repeat(120)) });
    const link = await screen.findByRole("link", {
      name: `Agent: ${"a".repeat(120)} · prod`,
    });
    expect(link).toHaveStyle({ overflowWrap: "anywhere" });
  });

  it("is only as wide as its text on the Runs tab", async () => {
    renderPage({ route: deploymentPath(ID, "runs") });
    const panel = await screen.findByTestId("panel-runs");
    const link = await within(panel).findByRole("link", { name: LINK });
    // Superseded the first draft, which set the wrapper's alignItems and would
    // have narrowed the metrics and panels below the link as well.
    expect(link).toHaveStyle({ alignSelf: "flex-start" });
    expect(link.parentElement).not.toHaveStyle({ alignItems: "flex-start" });
  });
});
