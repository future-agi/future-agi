import React from "react";
import { screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import SandboxesListPage from "../SandboxesListPage";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import { CAPS_V2, renderSandboxes } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: "Member" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const RAW_REASON = "Sandboxes are paused for this region.";

it.each([
  ["without a reason", {}],
  ["with an unverified reason", { reason: RAW_REASON }],
])(
  "shows only the generic network notice for a valid list %s",
  async (_, detail) => {
    const fetchImpl = vi.fn(async (url) => {
      expect(url).toBe(`/omega/api${sandboxRoutes.list()}`);
      return new Response(
        JSON.stringify({
          sandboxes: [],
          caps: {
            ...CAPS_V2,
            settings: { canEdit: false },
            createRefusal: {
              field: "network",
              code: "sandboxes_unavailable",
              ...detail,
            },
          },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });
    const api = createSandboxesApi(
      createOmegaClient({
        fetchImpl,
        mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
      }),
    );
    renderSandboxes(<SandboxesListPage />, { api });

    const notice = await screen.findByTestId("sandboxes-create-refusal");
    expect(notice).toBeVisible();
    expect(notice).toHaveTextContent(
      "New sandboxes can't be created until this is fixed.",
    );
    expect(document.body).not.toHaveTextContent(RAW_REASON);
    expect(screen.getByRole("button", { name: "New sandbox" })).toBeDisabled();
    expect(fetchImpl).toHaveBeenCalledTimes(1);
  },
);
