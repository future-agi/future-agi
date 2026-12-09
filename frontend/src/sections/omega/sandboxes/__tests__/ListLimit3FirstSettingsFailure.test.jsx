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
import { CAPS_V2, renderSandboxes } from "./helpers";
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

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const refused = {
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    sizes: CAPS_V2.sizes.map((size) => ({
      ...size,
      available: false,
      refusedBy: "host",
    })),
    createRefusal: {
      field: "size",
      code: "sandboxes_unavailable",
      reason: "No size can run here.",
    },
  },
};

it.each([
  [504, "sandboxes_unavailable"],
  [403, "role_forbidden"],
])(
  "shows a usable retry after the first required Settings read fails with HTTP %i",
  async (status, code) => {
    const firstSettings = Promise.withResolvers();
    const retrySettings = Promise.withResolvers();
    const list = vi.fn(() => json(refused));
    const settings = vi
      .fn()
      .mockReturnValueOnce(firstSettings.promise)
      .mockReturnValueOnce(retrySettings.promise);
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
    const bannerId = "sandboxes-create-refusal";
    const newSandbox = () =>
      screen.getByRole("button", { name: "New sandbox" });

    try {
      await waitFor(() => expect(settings).toHaveBeenCalledTimes(1));
      expect(newSandbox()).toBeDisabled();
      expect(screen.queryByTestId(bannerId)).not.toBeInTheDocument();

      await act(async () => firstSettings.resolve(json({ code }, status)));
      await waitFor(() =>
        expect(
          queryClient.getQueryState(sandboxKeys.settings("ws-a"))?.error,
        ).toMatchObject({ status }),
      );
      const banner = within(await screen.findByTestId(bannerId));
      expect(
        banner.getByRole("heading", {
          name: "No size can run without a deployment change",
        }),
      ).toBeVisible();
      expect(newSandbox()).toBeDisabled();
      const retry = banner.getByRole("button", { name: "Check again" });
      expect(retry).toBeEnabled();

      fireEvent.click(retry);
      await waitFor(() => expect(settings).toHaveBeenCalledTimes(2));
      expect(banner.getByRole("button", { name: "Checking…" })).toBe(retry);
      expect(retry).toBeDisabled();
      await act(async () => retrySettings.resolve(json({ code }, status)));

      const result = await banner.findByTestId("sandbox-refusal-check-result");
      expect(result).toHaveTextContent("Couldn't confirm availability");
      expect(result).toHaveTextContent(`HTTP ${status}`);
      expect(
        screen
          .getAllByText(/Couldn't confirm availability/)
          .map((node) => node.closest('[aria-live="polite"]')),
      ).toEqual([result]);
      expect(retry).toBeEnabled();
      expect(newSandbox()).toBeDisabled();
      expect(list).toHaveBeenCalledTimes(2);
    } finally {
      await act(async () => {
        firstSettings.resolve(json({ code }, status));
        retrySettings.resolve(json({ code }, status));
      });
    }
  },
);
