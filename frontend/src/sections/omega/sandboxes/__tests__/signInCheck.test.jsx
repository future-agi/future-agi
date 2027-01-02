// The Sandboxes pages open for every session Future AGI itself still accepts.
// Gate, minter, client and host axios instance are the real ones; the network
// is played (shared/__tests__/omegaServer.jsx).
import React from "react";
import { fireEvent, screen } from "@testing-library/react";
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
import { resetSignInProbe } from "src/sections/omega/shared/signInProbe";

import { createSandboxesApi } from "../api/sandboxesApi";
import SandboxesListPage from "../SandboxesListPage";
import {
  CAPS_V2,
  PROVIDER,
  fakeApi,
  renderSandboxes,
  sandboxView,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => {
  const { logout: signOut } = await import(
    "src/sections/omega/shared/__tests__/omegaServer"
  );
  return {
    ...(await importOriginal()),
    useSafeAuthContext: () => ({
      role: "Owner",
      user: { id: "u1" },
      authenticated: true,
      logout: signOut,
    }),
  };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));

const ROUTE = "/dashboard/sandboxes";

const sandbox = sandboxView();
const open = () => {
  const { omegaJson, omegaFetch } = realGateway((route) =>
    route.split("?")[0] === "/workspace/sandboxes"
      ? [
          200,
          {
            schemaVersion: "omega-workspace-sandboxes/v1",
            sandboxes: [sandbox],
            caps: CAPS_V2,
            provider: PROVIDER,
          },
        ]
      : [404, { error: { code: "not_found", message: "Not found." } }],
  );
  const { list } = createSandboxesApi({ omegaJson, omegaFetch });
  return renderSandboxes(<SandboxesListPage />, {
    api: fakeApi({ list }),
    route: ROUTE,
  });
};

let server;
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  server = startServer();
  logout.mockClear();
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(JSON.stringify({ live: true }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
    ),
  );
});
afterEach(() => {
  server.stop();
  resetSignInProbe();
  vi.unstubAllGlobals();
});

it("opens at once for a session that still works, and asks nothing", async () => {
  open();
  expect(await screen.findByText(sandbox.name)).toBeInTheDocument();
  expect(server.callsTo(STATUS)).toHaveLength(0);
  expect(document.body).not.toHaveTextContent(WALL);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("renews an expired access token without a word", async () => {
  rememberSession();
  server.session = SESSION.EXPIRED;
  open();
  expect(await screen.findByText(sandbox.name)).toBeInTheDocument();
  expect(server.callsTo(REFRESH)).toHaveLength(1);
  expect(document.body).not.toHaveTextContent(WALL);
  expect(logout).not.toHaveBeenCalled();
});

it("offers the sign-in page, and the way back, once the session has ended", async () => {
  // The login page opens by a real navigation, which jsdom only reports.
  const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
  server.session = SESSION.ENDED;
  open();
  const panel = await screen.findByTestId("sandbox-error-state");
  expect(panel).toHaveTextContent("You're signed out");
  fireEvent.click(screen.getByTestId("sandbox-sign-in"));
  expect(logout).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("location")).toHaveTextContent("/auth/jwt/login");
  quiet.mockRestore();
});

it("tells a support session that it can't use Omega, and keeps it signed in", async () => {
  rememberSession();
  server.session = SESSION.SUPPORT;
  open();
  const panel = await screen.findByTestId("sandbox-error-state");
  expect(panel).toHaveTextContent("A support session can't use Omega");
  expect(screen.queryByTestId("sandbox-sign-in")).toBeNull();
  expect(server.callsTo(REFRESH)).toHaveLength(0);
  expect(localStorage.getItem("accessToken")).toBe("an-old-access-token");
});
