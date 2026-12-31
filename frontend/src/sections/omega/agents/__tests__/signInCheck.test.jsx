// The Agents pages have no session gate: they hold the way to confirm
// themselves. Minter, client and host axios instance are the real ones; the
// network is played (shared/reauth/__tests__/server.jsx).
import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  logout,
  realGateway,
  startServer,
  typePassword,
} from "src/sections/omega/shared/reauth/__tests__/server";

import { createHostedAgentsApi } from "../api/hostedAgentsApi";
import AgentRecordPage from "../AgentRecordPage";
import AgentsListPage from "../AgentsListPage";
import { hostedList, supportTriage } from "./fixtures/agentRegistry";
import { renderAgents } from "./helpers";

vi.mock("src/auth/hooks/use-auth-context", async () => {
  const { logout: signOut } = await import(
    "src/sections/omega/shared/reauth/__tests__/server"
  );
  return { useSafeAuthContext: () => ({ role: "Owner", logout: signOut }) };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const NAME = supportTriage.name;
let server;
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  server = startServer();
  logout.mockClear();
});
afterEach(() => server.stop());

const open = (page, route) => {
  const { omegaJson } = realGateway((path) =>
    path.split("?")[0].endsWith(supportTriage.id)
      ? [200, supportTriage]
      : [200, hostedList],
  );
  return renderAgents(page, {
    hosted: createHostedAgentsApi({ omegaJson }),
    ...(route ? { route } : {}),
  });
};
const refresh = ({ queryClient }) =>
  act(async () => {
    await queryClient.invalidateQueries();
  });
const strip = () => screen.findByTestId("omega-reauth-notice");
const confirm = async () => {
  fireEvent.click(screen.getByTestId("omega-reauth-action"));
  await typePassword();
  await waitFor(() =>
    expect(screen.queryByTestId("omega-reauth-notice")).toBeNull(),
  );
};

it("the list opened with a check that is too old says so above it, and fills once confirmed", async () => {
  server.fresh = false;
  open(<AgentsListPage />);
  await strip();
  expect(
    await screen.findByText(
      "Hosted agents need a recent sign-in check. Use the button at the top of the page.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /retry|try again/i })).toBeNull();
  expect(document.body).not.toHaveTextContent(/session has ended|signed out/i);
  await confirm();
  expect(await screen.findByRole("link", { name: NAME })).toBeInTheDocument();
});

it.each([
  ["the list", <AgentsListPage key="list" />, undefined],
  [
    "a record",
    <AgentRecordPage key="record" />,
    `/dashboard/deployments/agents/hosted/${supportTriage.id}`,
  ],
])("%s that was loaded stays below the strip", async (_, page, route) => {
  const view = open(page, route);
  const shown = () => screen.getAllByText(NAME).length;
  await waitFor(() => expect(shown()).toBeGreaterThan(0));
  server.fresh = false;
  await refresh(view);
  await strip();
  expect(shown()).toBeGreaterThan(0);
  expect(screen.queryByTestId("deployment-error-state")).toBeNull();
  await confirm();
  expect(shown()).toBeGreaterThan(0);
});
