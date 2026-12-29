import React, { useState } from "react";
import { act, fireEvent, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, renderSandboxes, sandboxView } from "./helpers";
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

const listReply = (name) =>
  new Response(
    JSON.stringify({ caps: CAPS_V2, sandboxes: [sandboxView({ name })] }),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );

function ListVisit() {
  const [show, setShow] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setShow(!show)}>
        {show ? "Leave sandboxes" : "Open sandboxes"}
      </button>
      {show && <SandboxesListPage />}
    </>
  );
}

it("starts a new scoped list read on return while the prior visit is still fresh", async () => {
  vi.useFakeTimers();
  const returnRead = Promise.withResolvers();
  const fetchImpl = vi
    .fn()
    .mockImplementationOnce(() => listReply("First visit sandbox"))
    .mockReturnValueOnce(returnRead.promise);
  const api = createSandboxesApi(
    createOmegaClient({
      fetchImpl,
      mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
    }),
  );
  const openList = () =>
    fireEvent.click(screen.getByRole("button", { name: "Open sandboxes" }));
  const freshName = "Current visit sandbox";

  try {
    const { queryClient } = renderSandboxes(<ListVisit />, { api });
    const defaults = queryClient.getDefaultOptions();
    queryClient.setDefaultOptions({
      ...defaults,
      queries: { ...defaults.queries, staleTime: 5000 },
    });

    openList();
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByText("First visit sandbox")).toBeVisible();
    expect(screen.getByRole("button", { name: "New sandbox" })).toBeEnabled();
    expect(fetchImpl).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Leave sandboxes" }));
    expect(screen.queryByTestId("omega-tab-sandboxes")).not.toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(100));
    const listKey = sandboxKeys.list("ws-a");
    const previous = queryClient.getQueryState(listKey);
    expect(Date.now() - previous.dataUpdatedAt).toBeLessThan(5000);

    openList();
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByLabelText("Loading sandboxes")).toBeVisible();
    expect(screen.queryByText("First visit sandbox")).not.toBeInTheDocument();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(fetchImpl).toHaveBeenNthCalledWith(
      2,
      `/omega/api${sandboxRoutes.list()}`,
      expect.objectContaining({ method: "GET" }),
    );
    expect(queryClient.getQueryState(listKey)?.fetchStatus).toBe("fetching");

    await act(async () => {
      returnRead.resolve(listReply(freshName));
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(screen.getByText(freshName)).toBeVisible();
    expect(
      screen.queryByLabelText("Loading sandboxes"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New sandbox" })).toBeEnabled();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => returnRead.resolve(listReply(freshName)));
    vi.useRealTimers();
  }
});
