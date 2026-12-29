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

const listKey = sandboxKeys.list("ws-a");
const settingsKey = sandboxKeys.settings("ws-a");
const bannerId = "sandboxes-create-refusal";
const resultId = "sandbox-refusal-check-result";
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

async function openBanner(list, settings) {
  const api = createSandboxesApi(
    createOmegaClient({
      fetchImpl: async (url, init) => {
        if (url === `/omega/api${sandboxRoutes.list()}`) return list(init);
        if (url === `/omega/api${sandboxRoutes.settings()}`)
          return settings(init);
        throw new Error(`Unexpected test request: ${url}`);
      },
      mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
    }),
  );
  const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
  const banner = within(await screen.findByTestId(bannerId));
  const checkAgain = () => banner.getByRole("button", { name: "Check again" });
  return { banner, checkAgain, queryClient };
}

it("releases a cancelled banner check before an older list transport drains", async () => {
  const oldList = Promise.withResolvers();
  const manualSettings = Promise.withResolvers();
  const list = vi
    .fn(listReply)
    .mockImplementationOnce(listReply)
    .mockReturnValueOnce(oldList.promise);
  const settings = vi
    .fn(settingsReply)
    .mockImplementationOnce(settingsReply)
    .mockReturnValueOnce(manualSettings.promise);
  const { banner, checkAgain, queryClient } = await openBanner(list, settings);

  try {
    await act(async () => {
      void queryClient.refetchQueries({ queryKey: listKey });
    });
    await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
    await act(() => queryClient.cancelQueries({ queryKey: listKey }));
    expect(list.mock.calls[1][0].signal.aborted).toBe(true);

    fireEvent.click(checkAgain());
    expect(banner.getByRole("button", { name: "Checking…" })).toBeDisabled();
    await waitFor(() => expect(settings).toHaveBeenCalledTimes(2));
    expect(queryClient.getQueryState(listKey)?.fetchStatus).toBe("fetching");
    // The earlier transport deliberately ignored abort. No replacement can
    // reach the wire until it drains, though its observer is already fetching.
    expect(list).toHaveBeenCalledTimes(2);
    await act(async () => manualSettings.resolve(settingsReply()));
    await waitFor(() =>
      expect(queryClient.getQueryState(settingsKey)?.fetchStatus).toBe("idle"),
    );

    await act(() => queryClient.cancelQueries({ queryKey: listKey }));
    expect(queryClient.getQueryState(listKey)?.fetchStatus).toBe("idle");
    await waitFor(() => expect(checkAgain()).toBeEnabled());
    expect(banner.queryByTestId(resultId)).not.toBeInTheDocument();
  } finally {
    await act(async () => {
      oldList.resolve(listReply());
      manualSettings.resolve(settingsReply());
    });
  }
  expect(list).toHaveBeenCalledTimes(2);
  expect(banner.queryByTestId(resultId)).not.toBeInTheDocument();
});

it("reports a list failure without waiting for the replacement Settings read", async () => {
  const manualList = Promise.withResolvers();
  const manualSettings = Promise.withResolvers();
  const replacementSettings = Promise.withResolvers();
  const list = vi
    .fn(listReply)
    .mockImplementationOnce(listReply)
    .mockReturnValueOnce(manualList.promise);
  const settings = vi
    .fn(settingsReply)
    .mockImplementationOnce(settingsReply)
    .mockReturnValueOnce(manualSettings.promise)
    .mockReturnValueOnce(replacementSettings.promise);
  const { banner, checkAgain, queryClient } = await openBanner(list, settings);
  let refresh;

  try {
    fireEvent.click(checkAgain());
    await waitFor(() => {
      expect(list).toHaveBeenCalledTimes(2);
      expect(settings).toHaveBeenCalledTimes(2);
    });
    await act(async () => {
      refresh = queryClient.refetchQueries({ queryKey: settingsKey });
    });
    expect(settings.mock.calls[1][0].signal.aborted).toBe(true);

    await act(async () =>
      manualList.resolve(json({ code: "sandboxes_unavailable" }, 504)),
    );
    const result = await banner.findByTestId(resultId);
    expect(result).toHaveTextContent("Couldn't confirm availability");
    expect(result).toHaveTextContent("HTTP 504");
    expect(checkAgain()).toBeEnabled();
    expect(queryClient.getQueryState(settingsKey)?.fetchStatus).toBe(
      "fetching",
    );
  } finally {
    await act(async () => {
      manualList.resolve(listReply());
      manualSettings.resolve(settingsReply());
      replacementSettings.resolve(settingsReply());
      await refresh;
    });
  }
  expect(settings).toHaveBeenCalledTimes(3);
});
