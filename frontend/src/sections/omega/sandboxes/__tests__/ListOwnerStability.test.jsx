import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import SandboxesListPage from "../SandboxesListPage";
import { createSandboxesApi } from "../api/sandboxesApi";
import { CAPS_V2, renderSandboxes } from "./helpers";
import { session, workspace } from "./session-mock";

const reader = { authenticated: true, user: null, role: "Member" };
const organization = { isReady: false, currentOrganizationId: "org-a" };
const updatesAccess = vi.fn(() => ({ allowed: true }));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => organization,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/api/hostUpdates/host-update-status", () => ({
  useHostUpdateAccess: () => updatesAccess(),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const LIST = "/omega/api/workspace/sandboxes";
const ROUTE = "/dashboard/sandboxes";
const FOCUS_INTENT = "sandboxes.recovery.sign-in-focus";
const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

function renderList({
  list = () => json({ sandboxes: [], caps: CAPS_V2 }),
  settings,
} = {}) {
  const fetchImpl = vi.fn(async (url, init) => {
    if (!init?.method || init.method === "GET") {
      if (url === LIST) return list();
      if (url === `${LIST}/settings` && settings) return settings();
      if (url === "/omega/api/workspace/environments")
        return json({ environments: [] });
    }
    throw new Error(`Unexpected test request: ${url}`);
  });
  const { omegaJson } = createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion: async () => ({
      token: "synthetic.delegate.token",
      expiresAt: Date.now() + 45_000,
    }),
  });
  return renderSandboxes(<SandboxesListPage />, {
    api: createSandboxesApi({ omegaJson }),
  });
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  organization.isReady = false;
  updatesAccess.mockClear();
});

afterEach(() => sessionStorage.removeItem(FOCUS_INTENT));

it("keeps a validly opened drawer and its typed draft when organization readiness arrives", async () => {
  const { rerender } = renderList();
  const entry = await screen.findByRole("button", { name: "New sandbox" });
  expect(entry).toBeEnabled();
  expect(updatesAccess).not.toHaveBeenCalled();
  fireEvent.click(entry);
  const drawer = await screen.findByTestId("create-sandbox-drawer");
  const name = within(drawer).getByTestId("create-name");
  fireEvent.change(name, { target: { value: "draft-before-readiness" } });

  organization.isReady = true;
  rerender(
    <Routes>
      <Route path={ROUTE} element={<SandboxesListPage />} />
      <Route path={`${ROUTE}/:id/:tab?`} element={<SandboxesListPage />} />
    </Routes>,
  );
  expect(updatesAccess).toHaveBeenCalled();
  expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
  expect(within(drawer).getByTestId("create-name")).toHaveValue(
    "draft-before-readiness",
  );
  expect(
    within(drawer).getByRole("button", { name: "Launch Sandbox" }),
  ).toBeEnabled();
});

it("passes the typed refusal and expected member Settings denial back to the legacy banner check", async () => {
  const list = vi.fn(() =>
    json({
      sandboxes: [],
      caps: {
        ...CAPS_V2,
        settings: { canEdit: false },
        sizes: [{ ...CAPS_V2.sizes[0], available: false, refusedBy: "host" }],
        createRefusal: { field: "size", code: "sandboxes_unavailable" },
      },
    }),
  );
  const settings = vi.fn(() => json({ code: "role_forbidden" }, 403));
  renderList({ list, settings });
  const banner = within(await screen.findByTestId("sandboxes-create-refusal"));
  expect(list).toHaveBeenCalledTimes(1);
  expect(settings).toHaveBeenCalledTimes(1);
  fireEvent.click(banner.getByRole("button", { name: "Check again" }));
  const result = await banner.findByTestId("sandbox-refusal-check-result");
  expect(within(result).getByText("Creation is still blocked")).toBeVisible();
  expect(list).toHaveBeenCalledTimes(2);
  expect(settings).toHaveBeenCalledTimes(2);
});

it.each([
  [
    "matching",
    () => ({ route: ROUTE, workspace: workspace.currentWorkspaceId }),
    true,
  ],
  ["other workspace", () => ({ route: ROUTE, workspace: "ws-other" }), false],
  [
    "other route",
    () => ({
      route: `${ROUTE}/another`,
      workspace: workspace.currentWorkspaceId,
    }),
    false,
  ],
])(
  "consumes the %s sign-in focus intent only after a fresh healthy list",
  async (_case, intent, focus) => {
    window.history.replaceState(null, "", ROUTE);
    try {
      sessionStorage.setItem(
        FOCUS_INTENT,
        JSON.stringify({ ...intent(), until: Date.now() + 30_000 }),
      );
      let respond;
      const reply = new Promise((resolve) => {
        respond = resolve;
      });
      const list = vi.fn(() => reply);
      renderList({ list });
      await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
      const heading = screen.getByRole("heading", { name: "Sandboxes" });
      expect(sessionStorage.getItem(FOCUS_INTENT)).not.toBeNull();
      expect(heading).not.toHaveFocus();

      await act(async () => respond(json({ sandboxes: [], caps: CAPS_V2 })));
      expect(await screen.findByTestId("sandboxes-empty")).toBeVisible();
      await waitFor(() =>
        expect(sessionStorage.getItem(FOCUS_INTENT)).toBeNull(),
      );
      if (focus) expect(heading).toHaveFocus();
      else expect(heading).not.toHaveFocus();
    } finally {
      window.history.replaceState(null, "", "/");
    }
  },
);
