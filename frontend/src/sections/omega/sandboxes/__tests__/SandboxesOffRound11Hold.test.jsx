import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared";

import { createSandboxesApi } from "../api/sandboxesApi";
import { renderSandboxes } from "./helpers";
import { session } from "./session-mock";

const reader = { authenticated: true, user: null, role: "Admin" };
const deployment = { isSuccess: true, mode: "oss" };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: true, currentOrganizationId: "org-a" }),
}));
vi.mock("src/hooks/useDeploymentMode", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentMode: () => deployment,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceDisplayName: "Acme Labs" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

const httpError = (status, code, message) => () =>
  new Response(JSON.stringify({ code, message }), {
    status,
    headers: { "content-type": "application/json" },
  });
const service503 = httpError(
  503,
  "sandboxes_unavailable",
  "Service unavailable.",
);
// A failure the list does not retry, so the check ends at once.
const badRequest = httpError(400, "bad_request", "That didn't work");
const STATUS = "Status: 503 — unavailable";

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { id: "user-a", organization_role: "Owner", org_level: 15 };
  deployment.mode = "oss";
});

describe("R11 a failed check keeps the last off answer", () => {
  it("a 503 off page stays, with its diagnostic, when Check again's read fails for another reason", async () => {
    let answer = service503;
    const list = vi.fn(async () => answer());
    const api = createSandboxesApi(
      createOmegaClient({
        basePath: "/omega/api",
        fetchImpl: list,
        mintAssertion: async () => ({ token: "test" }),
      }),
    );
    renderSandboxes(<SandboxesListPage />, { api });
    const mounted = await screen.findByTestId("sandboxes-recovery");
    expect(mounted).toHaveAttribute("data-cause", "SERVICE");
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
    const off = within(mounted);
    expect(off.getByText(STATUS, { exact: true })).toBeVisible();
    fireEvent.click(
      off.getByRole("button", { name: "Show what will be copied" }),
    );
    const preview = off.getByTestId("recovery-preview");
    const finding = within(preview).getByText(
      "We don't know what's preventing Sandboxes from opening.",
    );
    expect(finding).toBeVisible();
    answer = badRequest;
    const before = list.mock.calls.length;
    fireEvent.click(off.getByRole("button", { name: "Check again" }));
    await waitFor(() =>
      expect(screen.getByTestId("recovery-check-result")).toHaveAttribute(
        "data-outcome",
        "failed",
      ),
    );
    expect(list.mock.calls.length).toBeGreaterThan(before);
    const page = screen.getByTestId("sandboxes-recovery");
    expect(page).toBe(mounted);
    expect(page).toHaveAttribute("data-cause", "SERVICE");
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
    expect(
      off.getByRole("button", { name: "Check again" }),
    ).not.toHaveAttribute("aria-disabled", "true");
    expect(off.getByRole("button", { name: "Check again" })).toBeEnabled();
    expect(off.getByText(STATUS, { exact: true })).toBeVisible();
    expect(finding).toBeVisible();
    expect(screen.queryByTestId("sandbox-error-state")).toBeNull();
    expect(document.body).not.toHaveTextContent(
      /No sandbox host is connected\.|Still no sandbox host|Still off — checked/,
    );
  });
});
