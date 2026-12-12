import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { fakeApi, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

// S1: on the documented Standalone install there is no Omega gateway. The
// UI's own nginx answers GET /omega/api/healthz with 200 {"live": false}
// (deploy/standalone/nginx.conf), while the session exchange is refused
// (404 product_not_admitted, or 503 when no signer is configured). The
// Sandboxes page must show the redesign's "no sandbox host" cause from
// resolveRecovery, not the generic "Omega can't complete this request".

const viewer = { role: "admin" };
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
    currentWorkspaceRole: viewer.role === "admin" ? "Admin" : "Member",
  }),
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({
    authenticated: false,
    user: {
      id: "user-a",
      organization_role: viewer.role === "admin" ? "Owner" : "Member",
    },
    role: viewer.role === "admin" ? "Admin" : "Member",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const GENERIC = "Omega can't complete this request right now.";
const TITLE = "Sandboxes are off on this deployment";
const SENTENCE = "No sandbox host is connected.";

const healthz = (status, body, type = "application/json") =>
  new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status,
    headers: { "content-type": type },
  });

let fetchSpy;
function scriptHealthz(answer) {
  fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (url) => {
    if (String(url).endsWith("/omega/api/healthz")) return answer();
    throw new TypeError("unexpected request");
  });
}

const EXCHANGE_REFUSALS = [
  {
    name: "exchange unavailable (503)",
    state: "unavailable",
    code: "session_exchange_unavailable",
  },
  {
    name: "gateway absent after a minted session",
    state: "unavailable",
    code: "gateway_unavailable",
  },
];

let writeText;
beforeEach(() => {
  writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
});
afterEach(() => {
  vi.restoreAllMocks();
  Object.assign(session, { state: "ready", code: null, message: null });
});

function refuse({ state, code }) {
  Object.assign(session, {
    state,
    code,
    title: "Omega isn't available in this workspace right now",
    message: GENERIC,
    recheck: vi.fn(async () => ({ state, code, message: GENERIC })),
  });
}

describe.each(EXCHANGE_REFUSALS)(
  "Standalone without Omega: $name",
  (refusal) => {
    it.each(["admin", "member"])(
      "shows the no-host recovery screen for a %s, not the generic error",
      async (role) => {
        viewer.role = role;
        refuse(refusal);
        scriptHealthz(() => healthz(200, { live: false }));
        const api = fakeApi({
          list: vi.fn(async () => {
            throw Object.assign(new Error("not found"), { status: 404 });
          }),
        });
        renderSandboxes(<SandboxesListPage />, { api });
        const panel = await screen.findByTestId("sandboxes-recovery");
        expect(panel).toHaveAttribute("data-cause", "HOST");
        expect(
          within(panel).getByRole("heading", { level: 2, name: TITLE }),
        ).toBeInTheDocument();
        expect(panel).toHaveTextContent(SENTENCE);
        expect(document.body).not.toHaveTextContent(GENERIC);
        expect(screen.getByTestId("new-sandbox")).toBeDisabled();
        expect(
          screen.getByText(
            "Can't create sandboxes: no sandbox host is connected.",
          ),
        ).toBeInTheDocument();
        const copy = within(panel).getByTestId("recovery-action-copy-request");
        expect(copy).toHaveTextContent(
          role === "admin"
            ? "Copy request for your deployment admin"
            : "Copy request for your workspace admin",
        );
        if (role === "admin")
          expect(
            within(panel).getByTestId("recovery-action-open-setup-guide"),
          ).toBeInTheDocument();
        else expect(panel).not.toHaveTextContent("Open setup guide");
      },
    );
  },
);

describe("Standalone install signal", () => {
  it("keeps the generic session panel when the gateway check can't be read", async () => {
    viewer.role = "admin";
    refuse(EXCHANGE_REFUSALS[0]);
    scriptHealthz(() => {
      throw new TypeError("Failed to fetch");
    });
    renderSandboxes(<SandboxesListPage />, { api: fakeApi() });
    expect((await screen.findAllByText(GENERIC)).length).toBeGreaterThan(0);
    expect(screen.queryByTestId("sandboxes-recovery")).toBeNull();
  });

  it("keeps the generic session panel when a live gateway answers", async () => {
    viewer.role = "admin";
    refuse(EXCHANGE_REFUSALS[0]);
    scriptHealthz(() => healthz(200, { live: true }));
    renderSandboxes(<SandboxesListPage />, { api: fakeApi() });
    expect((await screen.findAllByText(GENERIC)).length).toBeGreaterThan(0);
    expect(screen.queryByTestId("sandboxes-recovery")).toBeNull();
  });

  it("Check again asks again and reports the same cause in the result slot", async () => {
    viewer.role = "admin";
    refuse(EXCHANGE_REFUSALS[0]);
    scriptHealthz(() => healthz(200, { live: false }));
    renderSandboxes(<SandboxesListPage />, { api: fakeApi() });
    const panel = await screen.findByTestId("sandboxes-recovery");
    const before = fetchSpy.mock.calls.length;
    fireEvent.click(within(panel).getByTestId("recovery-action-check-again"));
    await waitFor(() =>
      expect(screen.getByTestId("recovery-check-result")).toHaveTextContent(
        /Still off — checked/,
      ),
    );
    expect(session.recheck).toHaveBeenCalled();
    expect(fetchSpy.mock.calls.length).toBeGreaterThan(before);
  });
});
