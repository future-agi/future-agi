import React from "react";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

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
const CAPS = { ...CAPS_V2, settings: { canEdit: false } };
const healthy = { sandboxes: [], caps: CAPS };
const refusal = (field) => ({ field, code: "sandboxes_unavailable" });
const hostOff = {
  caps: { ...CAPS, createRefusal: refusal("deployment") },
};
const json = (body) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
const poll = () => act(async () => vi.advanceTimersByTimeAsync(15_001));

afterEach(() => vi.useRealTimers());

it.each([
  ["deployment", false],
  ["network", false],
  ["deployment", true],
])(
  "keeps a rejected %s poll out of an open drawer (held host: %s)",
  async (field, heldHost) => {
    vi.useFakeTimers();
    const answers = [
      healthy,
      ...(heldHost ? [hostOff] : []),
      {
        sandboxes: [null],
        caps: {
          ...CAPS,
          createRefusal: { ...refusal(field), reason: RAW_REASON },
        },
      },
      healthy,
    ];
    const readList = vi.fn(async () => json(answers.shift()));
    const fetchImpl = vi.fn(async (url, options) => {
      expect(options.method || "GET").toBe("GET");
      if (url === `/omega/api${sandboxRoutes.list()}`) return readList();
      expect(url).toBe("/omega/api/workspace/environments");
      return json({ environments: [] });
    });
    const api = createSandboxesApi(
      createOmegaClient({
        fetchImpl,
        mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
      }),
    );
    const { container } = renderSandboxes(<SandboxesListPage />, { api });
    await act(async () => vi.advanceTimersByTimeAsync(1));
    const entry = screen.getByRole("button", { name: "New sandbox" });
    expect(entry).toBeEnabled();
    expect(readList).toHaveBeenCalledTimes(1);
    fireEvent.click(entry);
    const drawer = screen.getByTestId("create-sandbox-drawer");
    const submit = within(drawer).getByRole("button", {
      name: "Launch Sandbox",
    });
    expect(submit).toBeEnabled();
    fireEvent.change(within(drawer).getByTestId("create-name"), {
      target: { value: "retained-draft" },
    });

    if (heldHost) {
      await poll();
      expect(readList).toHaveBeenCalledTimes(2);
      const recovery = screen.getByTestId("sandboxes-recovery");
      expect(recovery).toHaveAttribute("data-cause", "HOST");
      expect(recovery).toHaveTextContent("No sandbox host is connected.");
      expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
      expect(
        within(drawer).getByRole("heading", { name: "Creation is blocked" }),
      ).toBeVisible();
      expect(submit).toBeDisabled();
    }
    await poll();
    expect(readList).toHaveBeenCalledTimes(heldHost ? 3 : 2);
    expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
    expect(submit).toBeDisabled();
    expect(container).toHaveAttribute("aria-hidden", "true");
    expect(document.body).not.toHaveTextContent(RAW_REASON);
    expect(submit).toHaveAccessibleDescription(
      "New sandboxes can't be created until this is fixed.",
    );

    await poll();
    expect(readList).toHaveBeenCalledTimes(heldHost ? 4 : 3);
    expect(screen.getByTestId("create-sandbox-drawer")).toBe(drawer);
    expect(within(drawer).getByTestId("create-name")).toHaveValue(
      "retained-draft",
    );
    expect(submit).toBeEnabled();
  },
);
