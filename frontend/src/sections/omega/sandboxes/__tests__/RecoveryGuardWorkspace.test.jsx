import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi } from "../api/sandboxesApi";
import { resolveRecovery } from "../lib/recovery";
import { guardRecovery } from "../lib/recoveryGuard";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, renderSandboxes } from "./helpers";
import { c1, confirmed, evidence, member } from "./recoveryFixtures";
import { session } from "./session-mock";

const retired = { id: "ws-retired", name: "Retired Lab" };
const next = { id: "ws-new", name: "New Lab" };
const reader = { authenticated: true, user: null, role: "Member" };
let selected = retired;

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ isReady: false }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: selected.id,
    currentWorkspaceDisplayName: selected.name,
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("../lib/recovery", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, resolveRecovery: vi.fn(actual.resolveRecovery) };
});

const { resolveRecovery: realResolve } =
  await vi.importActual("../lib/recovery");
const fallback = { model: null, fallback: true };
const route = "/dashboard/sandboxes";
const listUrl = "/omega/api/workspace/sandboxes";
const panelId = "sandboxes-unavailable";
const copyLabel = "Copy request for your workspace admin";
const hostAnswer = (id) => ({ ...c1, scope: { ...c1.scope, workspaceId: id } });
const nextViewer = { ...member, workspaceName: next.name };
const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");

beforeEach(() => {
  selected = retired;
  resolveRecovery.mockReset().mockImplementation(realResolve);
});

afterEach(() => {
  if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
  else delete navigator.clipboard;
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function listResponse(off = true) {
  return new Response(
    JSON.stringify({
      schemaVersion: "omega-workspace-sandboxes/v1",
      sandboxes: [],
      caps: {
        ...CAPS_V2,
        settings: { canEdit: false },
        ...(off && {
          createRefusal: { field: "deployment", code: "sandboxes_unavailable" },
        }),
      },
    }),
    { headers: { "content-type": "application/json" } },
  );
}

it("BS-RESOLVER-FROZEN keeps a retired workspace model out of the list through a switch, a retry and a branch swap", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  const open = vi.spyOn(window, "open").mockImplementation(() => null);
  const fetchImpl = vi.fn(async (url) => {
    if (url === listUrl) return listResponse();
    throw new Error(`Unexpected test request: ${url}`);
  });
  vi.setSystemTime(new Date("2026-11-27T14:32:05Z"));
  const api = createSandboxesApi(
    createOmegaClient({
      fetchImpl,
      mintAssertion: async () => ({ token: "test" }),
    }),
  );
  const { queryClient, rerender } = renderSandboxes(<SandboxesListPage />, {
    api,
  });
  expect(await screen.findByRole("button", { name: copyLabel })).toBeEnabled();
  const prior = resolveRecovery.mock.results.findLast(
    ({ value }) => value?.cause === "HOST",
  ).value;
  expect(prior.request.text).toContain("Workspace: Retired Lab");
  expect(prior.request.text).toContain("Checked at: 27 Nov 2026, 14:32:05 UTC");

  const newRead = Promise.withResolvers();
  fetchImpl.mockReturnValueOnce(newRead.promise);
  const replay = vi.fn(() => prior);
  resolveRecovery.mockImplementation((input, viewer) =>
    (input.current ?? input.held)?.wire.marker === "deployment-off"
      ? replay(input, viewer)
      : realResolve(input, viewer),
  );
  selected = next;
  vi.setSystemTime(new Date("2026-11-27T14:33:05Z"));
  rerender(
    <Routes>
      <Route path={route} element={<SandboxesListPage />} />
    </Routes>,
  );
  await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(2));
  expect(screen.getByTestId("omega-tab-sandboxes")).not.toHaveTextContent(
    retired.name,
  );
  expect(
    screen.queryByRole("button", { name: copyLabel }),
  ).not.toBeInTheDocument();
  await act(async () => newRead.resolve(listResponse()));
  await waitFor(() =>
    expect(replay).toHaveBeenCalledWith(
      expect.objectContaining({
        current: expect.objectContaining({
          scope: expect.objectContaining({ workspaceId: next.id }),
          checkedAt: Date.parse("2026-11-27T14:33:05Z"),
        }),
      }),
      nextViewer,
    ),
  );

  const assertNeutral = () => {
    const panel = within(screen.getByTestId(panelId));
    expect(screen.getByTestId("omega-tab-sandboxes")).not.toHaveTextContent(
      retired.name,
    );
    expect(panel.getByText("Couldn't show sandbox recovery.")).toBeVisible();
    const entry = screen.getByRole("button", { name: "New sandbox" });
    expect(entry).toBeDisabled();
    expect(entry).toHaveAccessibleDescription(
      "Can't create sandboxes: availability could not be confirmed.",
    );
    expect(panel.queryByTestId("sandbox-check-result")).not.toBeInTheDocument();
    const copy = panel.queryByRole("button", { name: copyLabel });
    if (copy) {
      expect(copy).toBeDisabled();
      fireEvent.click(copy);
    }
    expect(panel.queryByRole("link")).not.toBeInTheDocument();
    expect(writeText).not.toHaveBeenCalled();
    expect(open).not.toHaveBeenCalled();
    const location = screen.getByTestId("location");
    expect(location.textContent).toBe(route);
    expect(location).toHaveAttribute("data-hash", "");
    return panel;
  };
  const retry = Promise.withResolvers();
  fetchImpl.mockReturnValueOnce(retry.promise);
  fireEvent.click(assertNeutral().getByRole("button", { name: "Check again" }));
  expect(
    assertNeutral().getByRole("button", { name: "Checking…" }),
  ).toBeVisible();
  await waitFor(() => expect(fetchImpl).toHaveBeenCalledTimes(3));
  await act(async () => retry.resolve(listResponse()));
  expect(
    await screen.findByRole("button", { name: "Check again" }),
  ).toBeEnabled();
  assertNeutral();

  const refetch = () =>
    queryClient.refetchQueries({ queryKey: sandboxKeys.list(next.id) });
  fetchImpl.mockResolvedValueOnce(listResponse(false));
  await act(refetch);
  expect(await screen.findByTestId("sandboxes-empty")).toBeVisible();
  expect(screen.queryByTestId(panelId)).not.toBeInTheDocument();
  await act(refetch);
  await screen.findByTestId(panelId);
  assertNeutral();

  resolveRecovery.mockImplementation(realResolve);
  fireEvent.click(screen.getByRole("button", { name: "Check again" }));
  const copy = await screen.findByRole("button", { name: copyLabel });
  await act(async () => fireEvent.click(copy));
  expect(writeText).toHaveBeenCalledExactlyOnceWith(
    expect.stringContaining("Workspace: New Lab\n"),
  );
  expect(writeText).not.toHaveBeenCalledWith(
    expect.stringContaining(retired.name),
  );
});

describe("Default recovery guard workspace validation", () => {
  it("BS-RESOLVER-FROZEN rejects a cached identity from another workspace even when the projection matches", () => {
    const prior = realResolve(evidence(hostAnswer(retired.id)), nextViewer);
    const current = evidence(hostAnswer(next.id));
    expect(prior).toEqual(realResolve(current, nextViewer));
    resolveRecovery.mockReturnValue(prior);
    expect(guardRecovery(current, nextViewer)).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a prior workspace model when the current answer is held", () => {
    const current = evidence(hostAnswer(next.id));
    const interactions = { ...current.interactions, checking: true };
    const held = evidence(null, {
      scope: current.scope,
      held: current.current,
      interactions,
    });
    const prior = realResolve(
      evidence(hostAnswer(retired.id), { interactions }),
      nextViewer,
    );
    expect(prior).toEqual(realResolve(held, nextViewer));
    resolveRecovery.mockReturnValue(prior);
    expect(guardRecovery(held, nextViewer)).toEqual(fallback);
  });

  it("BS-RESOLVER-FROZEN rejects a stale model on a settled retry with the same HOST identity", () => {
    const current = hostAnswer(next.id);
    const prior = realResolve(evidence(current), nextViewer);
    const retried = confirmed(current);
    expect(retried.current.identity).toBe(current.identity);
    expect(realResolve(retried, nextViewer).check.outcome).toBe("same");
    resolveRecovery.mockReturnValue(prior);
    expect(guardRecovery(retried, nextViewer)).toEqual(fallback);
  });

  it.each(["request", "body"])(
    "BS-RESOLVER-FROZEN rejects stale workspace text in the %s of a model computed for current evidence",
    (field) => {
      const input = evidence(hostAnswer(next.id));
      const model = realResolve(input, nextViewer);
      const oldCopy = realResolve(input, {
        ...nextViewer,
        workspaceName: retired.name,
      });
      // Retain the candidate's identity and current evidence, replacing only copy.
      model[field] = oldCopy[field];
      resolveRecovery.mockReturnValue(model);
      expect(guardRecovery(input, nextViewer)).toEqual(fallback);
    },
  );
});
