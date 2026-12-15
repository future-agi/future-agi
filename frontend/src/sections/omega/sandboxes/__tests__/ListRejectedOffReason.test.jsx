import React from "react";
import { act, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";

import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, fakeApi, renderSandboxes } from "./helpers";
import { session } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: "Member" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const RAW_REASON = "Sandboxes are paused for this region.";
const NEUTRAL_REASON =
  "Can't create sandboxes: availability could not be confirmed.";
const healthy = { sandboxes: [], caps: CAPS_V2 };
const refusedCaps = (field) => ({
  ...CAPS_V2,
  createRefusal: {
    code: "sandboxes_unavailable",
    field,
    reason: RAW_REASON,
  },
});
const rejected = (field) => ({ sandboxes: [null], caps: refusedCaps(field) });

function renderList(...answers) {
  const fetchImpl = vi.fn(async (url) => {
    expect(url).toBe(`/omega/api${sandboxRoutes.list()}`);
    return new Response(JSON.stringify(answers.shift()), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  const api = createSandboxesApi(
    createOmegaClient({
      fetchImpl,
      mintAssertion: async () => ({ token: "synthetic.delegate.token" }),
    }),
  );
  renderSandboxes(<SandboxesListPage />, { api });
  return fetchImpl;
}

function expectNeutralRefusal() {
  expect(document.body).not.toHaveTextContent(RAW_REASON);
  expect(
    screen.queryByTestId("sandboxes-create-refusal"),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "New sandbox" })).toBeDisabled();
  expect(screen.getByText(NEUTRAL_REASON)).toBeVisible();
}

afterEach(() => vi.useRealTimers());

it.each(["deployment", "network"])(
  "keeps a rejected %s reason out of the document after a healthy list poll",
  async (field) => {
    vi.useFakeTimers();
    const fetchImpl = renderList(healthy, rejected(field));
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByRole("button", { name: "New sandbox" })).toBeEnabled();
    expect(fetchImpl).toHaveBeenCalledTimes(1);

    await act(async () => vi.advanceTimersByTimeAsync(15_001));
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expectNeutralRefusal();
  },
);

it.each(["deployment", "network"])(
  "keeps a rejected %s reason out of the document on the first list read",
  async (field) => {
    const fetchImpl = renderList(rejected(field));
    await screen.findByRole("button", { name: "New sandbox" });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expectNeutralRefusal();
  },
);

it("keeps the legacy network notice generic when the list rows are valid", async () => {
  const api = fakeApi({
    list: vi.fn().mockResolvedValue({
      sandboxes: [],
      caps: refusedCaps("network"),
    }),
  });
  renderSandboxes(<SandboxesListPage />, { api });
  const banner = await screen.findByTestId("sandboxes-create-refusal");
  expect(document.body).not.toHaveTextContent(RAW_REASON);
  expect(banner).toHaveTextContent(
    "New sandboxes can't be created until this is fixed.",
  );
  expect(screen.getByRole("button", { name: "New sandbox" })).toBeDisabled();
});
