// The Agents pages open for every session Future AGI itself still accepts.
// Minter, client and host axios instance are the real ones; the network is
// played (shared/__tests__/omegaServer.jsx).
import React from "react";
import { screen } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, expect, it, vi } from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  REFRESH,
  SESSION,
  STATUS,
  WALL,
  logout,
  realGateway,
  rememberSession,
  startServer,
} from "src/sections/omega/shared/__tests__/omegaServer";

import { createHostedAgentsApi } from "../api/hostedAgentsApi";
import AgentRecordPage from "../AgentRecordPage";
import AgentsListPage from "../AgentsListPage";
import { hostedList, supportTriage } from "./fixtures/agentRegistry";
import { renderAgents } from "./helpers";

vi.mock("src/auth/hooks/use-auth-context", async () => {
  const { logout: signOut } = await import(
    "src/sections/omega/shared/__tests__/omegaServer"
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

it.each([
  ["the list", <AgentsListPage key="list" />, undefined],
  [
    "a record",
    <AgentRecordPage key="record" />,
    `/dashboard/deployments/agents/hosted/${supportTriage.id}`,
  ],
])(
  "%s opens, also when the access token had to be renewed",
  async (_, page, route) => {
    rememberSession();
    server.session = SESSION.EXPIRED;
    open(page, route);
    expect((await screen.findAllByText(NAME)).length).toBeGreaterThan(0);
    expect(server.callsTo(REFRESH)).toHaveLength(1);
    expect(server.callsTo(STATUS)).toHaveLength(0);
    expect(document.body).not.toHaveTextContent(WALL);
    expect(logout).not.toHaveBeenCalled();
  },
);

it("the list says why a support session sees no hosted agents, and keeps it signed in", async () => {
  rememberSession();
  server.session = SESSION.SUPPORT;
  open(<AgentsListPage />);
  expect(
    await screen.findByText(/Future AGI support started this session/),
  ).toBeInTheDocument();
  expect(server.callsTo(REFRESH)).toHaveLength(0);
  expect(localStorage.getItem("accessToken")).toBe("an-old-access-token");
});
