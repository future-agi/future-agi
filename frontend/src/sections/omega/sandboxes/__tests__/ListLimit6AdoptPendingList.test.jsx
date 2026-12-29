import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: "Admin" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const caps = {
  ...CAPS_V2,
  sizes: CAPS_V2.sizes.map((size) => ({
    ...size,
    available: false,
    refusedBy: "host",
  })),
  createRefusal: { field: "size", code: "sandboxes_unavailable" },
};
const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
const listReply = () => json({ caps, sandboxes: [] });
const settingsReply = () => json(settingsView({ caps }));

it.each([
  [200, "Creation is still blocked"],
  [403, "Couldn't confirm availability"],
])(
  "uses the existing list and Settings reads for a banner check with Settings HTTP %i",
  async (status, title) => {
    const heldSettings = Promise.withResolvers();
    const reply = () =>
      status === 200
        ? settingsReply()
        : json({ code: "role_forbidden" }, status);
    const list = vi.fn(listReply);
    const settings = vi
      .fn(reply)
      .mockImplementationOnce(settingsReply)
      .mockReturnValueOnce(heldSettings.promise);
    const api = createSandboxesApi(
      createOmegaClient({
        fetchImpl: (url) => {
          if (url === `/omega/api${sandboxRoutes.list()}`) return list();
          if (url === `/omega/api${sandboxRoutes.settings()}`)
            return settings();
          throw new Error(`Unexpected test request: ${url}`);
        },
        mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
      }),
    );
    const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
    const listKey = sandboxKeys.list("ws-a");
    const settingsKey = sandboxKeys.settings("ws-a");
    const banner = within(
      await screen.findByTestId("sandboxes-create-refusal"),
    );
    expect(list).toHaveBeenCalledTimes(1);
    expect(settings).toHaveBeenCalledTimes(1);

    try {
      await act(() => queryClient.refetchQueries({ queryKey: listKey }));
      await waitFor(() => expect(settings).toHaveBeenCalledTimes(2));
      expect(list).toHaveBeenCalledTimes(2);
      expect(queryClient.getQueryState(listKey)?.fetchStatus).toBe("idle");
      expect(queryClient.getQueryState(settingsKey)?.fetchStatus).toBe(
        "fetching",
      );

      fireEvent.click(banner.getByRole("button", { name: "Check again" }));
      expect(banner.getByRole("button", { name: "Checking…" })).toBeDisabled();
      await act(async () => heldSettings.resolve(reply()));

      expect(list).toHaveBeenCalledTimes(2);
      expect(settings).toHaveBeenCalledTimes(2);
      const result = await banner.findByTestId("sandbox-refusal-check-result");
      expect(within(result).getByText(title)).toBeVisible();
      expect(screen.getAllByText(title)).toHaveLength(1);
      expect(banner.getByRole("button", { name: "Check again" })).toBeEnabled();
      expect(
        screen.getByRole("button", { name: "New sandbox" }),
      ).toBeDisabled();
    } finally {
      await act(async () => heldSettings.resolve(reply()));
    }
  },
);
