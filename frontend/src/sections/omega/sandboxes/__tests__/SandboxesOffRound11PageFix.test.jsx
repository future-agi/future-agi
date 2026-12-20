import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import * as recoveryRead from "../lib/recoveryRead";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

let viewerRole = "Admin";
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: viewerRole }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const code = "sandboxes_unavailable";
const maintenance = "Sandboxes are paused for maintenance.";
const fallback = "Sandboxes aren't available right now.";
const listKey = sandboxKeys.list("ws-a");
const offList = (reason) => ({
  schemaVersion: "omega-workspace-sandboxes/v1",
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    createRefusal: { field: "deployment", code, reason },
  },
});

function json(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function wireApi(fetchImpl, mintAssertion = async () => ({ token: "test" })) {
  return createSandboxesApi(createOmegaClient({ fetchImpl, mintAssertion }));
}

// Every page here reads a confirmed off answer through the real wire adapter,
// so it lands on the redesigned recovery screen.
async function openPage(api, testId = "sandboxes-recovery") {
  const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
  const panel = await screen.findByTestId(testId);
  return { off: within(panel), panel, queryClient };
}

const openRecoveryPage = (api) => openPage(api, "sandboxes-recovery");

// The redesign keeps its result slot mounted; a published result is one with
// an outcome (the legacy slot only took its test id once a result completed).
function expectNoPublishedResult(off) {
  const slot = off.getByTestId("recovery-check-result");
  expect(slot).toHaveAttribute("data-outcome", "");
  expect(slot).not.toHaveTextContent(/ — (?:checked|tried) /);
}

async function check(off) {
  vi.setSystemTime(new Date("2026-11-27T14:32:15Z"));
  await act(async () =>
    fireEvent.click(off.getByRole("button", { name: "Check again" })),
  );
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  vi.setSystemTime(new Date("2026-11-27T14:32:05Z"));
});

afterEach(() => {
  vi.useRealTimers();
  delete navigator.clipboard;
});

it("keeps the maintenance answer when the off code arrives with a timeout", async () => {
  const fetchImpl = vi
    .fn()
    .mockResolvedValueOnce(json(200, offList(maintenance)))
    .mockResolvedValueOnce(json(504, { error: { code } }));
  const { off, panel } = await openRecoveryPage(wireApi(fetchImpl));
  await check(off);
  const result = off.getByTestId("recovery-check-result");
  expect(result).toHaveAttribute("data-outcome", "failed");
  expect(result).toHaveTextContent(
    "Couldn't confirm availability — tried 27 Nov 2026, 14:32:15 UTC",
  );
  expect(result).toHaveTextContent(
    "The server didn't get an answer in time. Try again in a moment.",
  );
  expect(panel).toHaveAttribute("data-cause", "REASON");
  await assertTwoLines(
    `Couldn't confirm availability — tried ${checkedTime}`,
    failureLine,
  );
  expect(off.getByText(maintenance)).toBeVisible();
});

it("asks the viewer to sign in when the exchange ends before the sandbox request", async () => {
  const mintAssertion = createAssertionMinter({
    post: vi
      .fn()
      .mockResolvedValueOnce({
        data: { tokenType: "Bearer", accessToken: "omega_delegate_test" },
      })
      .mockRejectedValue({ statusCode: 401, code: "not_authenticated" }),
  });
  const fetchImpl = vi.fn().mockResolvedValueOnce(json(200, offList()));
  const { off } = await openRecoveryPage(wireApi(fetchImpl, mintAssertion));
  await check(off);
  const result = off.getByTestId("recovery-check-result");
  expect(fetchImpl).toHaveBeenCalledTimes(1);
  expect(off.getByText("No sandbox host is connected.")).toBeVisible();
  expect(result).toHaveAttribute("data-outcome", "failed");
  expect(
    Array.from(result.querySelectorAll("p"), (line) => line.textContent),
  ).toEqual([
    `Couldn't confirm availability — tried ${checkedTime}`,
    "Your Future AGI session ended. Sign in again.",
  ]);
  expect(
    within(result).getByRole("button", { name: "Sign in", exact: true }),
  ).toBeVisible();
  expect(result).not.toHaveTextContent("your deployment admin");
});

it("does not publish a finding from a manual read superseded before it answers", async () => {
  const manual = Promise.withResolvers();
  const replacement = Promise.withResolvers();
  const list = vi
    .fn()
    .mockImplementationOnce(() => json(200, offList()))
    .mockImplementationOnce(() => manual.promise)
    .mockImplementationOnce(() => replacement.promise);
  const { off, queryClient } = await openPage(routeReads(list));
  const control = checkControl();
  act(() => control.focus());
  await check(off);
  const busy = off.getByRole("button", { name: "Checking…" });
  expect(busy).toBeEnabled();
  expect(busy).toHaveAttribute("aria-disabled", "true");
  expect(busy).toHaveAttribute("aria-busy", "true");
  expect(busy).toHaveFocus();
  await act(async () => fireEvent.click(busy));
  expect(list).toHaveBeenCalledTimes(2);

  const { signal } = list.mock.calls[1][0];
  let replacing;
  try {
    await act(async () => {
      replacing = queryClient.refetchQueries({ queryKey: listKey });
    });
    expect(signal.aborted).toBe(true);
    expectNoPublishedResult(off);
    // The wire double lets the cancelled transport reply late. Its stale
    // diagnosis must not publish while the replacement is still pending.
    await act(async () => manual.resolve(json(200, offList(maintenance))));
    await waitFor(() => expect(list).toHaveBeenCalledTimes(3));
    expect(off.getByText(heldCause, { exact: true })).toBeVisible();
    expect(
      off.queryByText(maintenance, { exact: true }),
    ).not.toBeInTheDocument();
    expectNoPublishedResult(off);
  } finally {
    await act(async () => {
      manual.resolve(json(200, offList(maintenance)));
      replacement.resolve(json(200, offList()));
      await replacing;
    });
  }
  expectNoPublishedResult(off);
});

it.each([
  ["the actual wire message", fallback, "stock", null],
  ["an omitted wire message", undefined, "absent", null],
  [
    "a message that cannot be shared",
    "Internal failure at /srv/private/info",
    "nonstock",
    "Not available to share",
  ],
])(
  "distinguishes %s in the diagnostic and copy preview",
  async (_name, message, kind, expected) => {
    const { off, panel, queryClient } = await openRecoveryPage(
      wireApi(async () => json(503, { error: { code, message } })),
    );
    // Stock and omitted text look the same in the UI, but have distinct wire facts.
    expect(
      queryClient.getQueryState(listKey)?.error?.sandboxesFacts?.message,
    ).toMatchObject({ kind });
    expect(panel).toHaveAttribute("data-cause", "SERVICE");
    expect(off.getByTestId("recovery-visible-status")).toHaveTextContent(
      /^Status: 503 — unavailable$/,
    );
    expect(off.queryByText("Server message")).not.toBeInTheDocument();
    fireEvent.click(
      off.getByRole("button", { name: "Show what will be copied" }),
    );
    const previewNode = off.getByTestId("recovery-preview");
    const preview = within(previewNode);
    expect(preview.getByText("For: your deployment admin")).toBeVisible();
    // The status shows once, above the actions; the disclosure never repeats it.
    expect(previewNode).not.toHaveTextContent(/Status/);
    expect(previewNode).not.toHaveTextContent(/503/);
    if (expected) {
      expect(
        preview.getByText("Server message").nextElementSibling.textContent,
      ).toBe(expected);
      expect(previewNode.textContent.match(/Server message/g)).toHaveLength(1);
    } else {
      expect(previewNode).not.toHaveTextContent(/Server message/);
      expect(previewNode).not.toHaveTextContent(/Not reported by the server\./);
    }
    expect(panel).not.toHaveTextContent(message ?? fallback);
  },
);

it.each([
  ["the actual stock wire message", fallback, null],
  ["an omitted wire message", undefined, null],
  [
    "a message that cannot be shared",
    "Internal failure at /srv/private/info",
    "Not available to share",
  ],
])(
  "handles %s in the diagnostic and copied details",
  async (_name, message, expected) => {
    const writeText = mockClipboard();
    const { off } = await openRecoveryPage(
      wireApi(async () => json(503, { error: { code, message } })),
    );
    fireEvent.click(
      off.getByRole("button", { name: "Show what will be copied" }),
    );
    // The redesign lists the diagnostic rows in the copy preview.
    const preview = within(off.getByTestId("recovery-preview"));
    const row = preview.queryByText("Server message", { exact: true });
    await act(async () =>
      fireEvent.click(
        off.getByRole("button", {
          name: "Copy details for your deployment admin",
        }),
      ),
    );
    expect(writeText).toHaveBeenCalledTimes(1);
    const [[details]] = writeText.mock.calls;
    const messageRows = details
      .split("\n")
      .filter((line) => line.startsWith("Server message:"));
    if (expected) {
      expect(row.nextElementSibling.textContent).toBe(expected);
      expect(messageRows).toEqual([`Server message: ${expected}`]);
    } else {
      expect(row).not.toBeInTheDocument();
      expect(messageRows).toEqual([]);
    }
    if (message) {
      expect(details).not.toContain(message);
      expect(off.queryByText(message, { exact: true })).not.toBeInTheDocument();
    }
  },
);

const settingsKey = sandboxKeys.settings("ws-a");
const initialTime = "27 Nov 2026, 14:32:05 UTC";
const checkedTime = "27 Nov 2026, 14:32:15 UTC";
const attemptTime = "2026-11-27T14:32:15Z";
const heldCause = "No sandbox host is connected.";
const checkControl = () => screen.getByRole("button", { name: "Check again" });
const failureLine =
  "The server didn't get an answer in time. Try again in a moment.";
async function assertTwoLines(
  outcome,
  next,
  name = "Sandboxes availability check",
) {
  await waitFor(() => {
    const result = screen.getByRole("status", { name });
    expect(result).toHaveAttribute("aria-live", "polite");
    expect(result.textContent).toBe(`${outcome}${next}`);
    expect(within(result).getByText(next, { exact: true })).toBeVisible();
  });
}

function mockClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  return writeText;
}

const hostForMember = () => ({
  ...offList(),
  caps: { ...offList().caps, settings: { canEdit: false } },
});

function sizeBlocked() {
  return {
    ...offList(),
    caps: {
      ...CAPS_V2,
      sizes: CAPS_V2.sizes.map((size) => ({
        ...size,
        available: false,
        refusedBy: "host",
      })),
      createRefusal: { field: "size", code, reason: "No size can run." },
    },
  };
}

function routeReads(list, settings = vi.fn()) {
  return wireApi((url, options) => {
    const route = url.replace(/^.*?(?=\/workspace\/sandboxes)/, "");
    if (options.method === "GET" && route === sandboxRoutes.list())
      return list(options);
    if (options.method === "GET" && route === sandboxRoutes.settings())
      return settings(options);
    throw new Error(`Unexpected test request: ${options.method} ${route}`);
  });
}

describe("Phase 2A check attempts", () => {
  it("L016 L024 L026 reports the exact two-line timeout result without altering the held clipboard", async () => {
    viewerRole = "Member";
    try {
      const writeText = mockClipboard();
      const list = vi
        .fn()
        .mockImplementationOnce(() => json(200, hostForMember()))
        .mockImplementationOnce(() => json(504, { error: { code } }));
      const { off } = await openPage(routeReads(list));
      const copy = off.getByRole("button", {
        name: "Copy request for your workspace admin",
      });
      await act(async () => fireEvent.click(copy));
      await check(off);
      expect(off.getByText(heldCause)).toBeVisible();
      await assertTwoLines(
        `Couldn't confirm availability — tried ${checkedTime}`,
        failureLine,
      );
      await act(async () => fireEvent.click(copy));
      const draft = [
        "Workspace: Acme Labs",
        heldCause,
        "Please pass this to the deployment admin and ask them to connect a sandbox host to this deployment.",
        `Checked at: ${initialTime}`,
      ].join("\n");
      expect(writeText.mock.calls).toEqual([[draft], [draft]]);
      expect(list).toHaveBeenCalledTimes(2);
    } finally {
      viewerRole = "Admin";
    }
  });

  it("L026 L027 reports a required Settings failure without replacing the held host answer", async () => {
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList()))
      .mockImplementationOnce(() => json(200, sizeBlocked()));
    const settings = vi.fn(() => json(504, { error: { code } }));
    const { off } = await openPage(routeReads(list, settings));
    await check(off);
    await waitFor(() => expect(settings).toHaveBeenCalledTimes(1));
    expect(screen.getByText(heldCause)).toBeVisible();
    await assertTwoLines(
      `Couldn't confirm availability — tried ${checkedTime}`,
      failureLine,
      "Sandbox creation check",
    );
    expect(list).toHaveBeenCalledTimes(2);
  });

  it("L026 the list owner reports a required Settings failure despite a cancelled list read and keeps creation blocked", async () => {
    const heldSettings = Promise.withResolvers();
    const heldList = Promise.withResolvers();
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, sizeBlocked()))
      .mockImplementationOnce(({ signal }) => {
        signal.addEventListener("abort", () => heldList.reject(signal.reason), {
          once: true,
        });
        return heldList.promise;
      });
    const settings = vi
      .fn()
      .mockImplementationOnce(() =>
        json(200, settingsView({ caps: sizeBlocked().caps })),
      )
      .mockImplementationOnce(() => heldSettings.promise);
    // Capture the mounted page's real coordinator without changing its reads or
    // publication. There is no migrated Check again on the scoped-refusal view yet.
    const createOwner = vi.spyOn(recoveryRead, "createRecoveryRead");
    try {
      const { queryClient } = renderSandboxes(<SandboxesListPage />, {
        api: routeReads(list, settings),
      });
      const owner = createOwner.mock.results.at(-1).value;
      await waitFor(() =>
        expect(queryClient.getQueryState(settingsKey)?.status).toBe("success"),
      );
      const newSandbox = () =>
        screen.getByRole("button", { name: "New sandbox" });
      expect(newSandbox()).toBeDisabled();
      // Start the existing Settings read first, as when a revalidation is already pending.
      await act(async () => {
        void queryClient.refetchQueries(
          { queryKey: settingsKey },
          { cancelRefetch: false },
        );
      });
      await waitFor(() => expect(settings).toHaveBeenCalledTimes(2));
      vi.setSystemTime(new Date(attemptTime));
      await act(async () => owner.checkAgain("list"));
      await waitFor(() => expect(list).toHaveBeenCalledTimes(2));
      const signal = list.mock.calls[1][0].signal;
      await act(() => queryClient.cancelQueries({ queryKey: listKey }));
      expect(signal.aborted).toBe(true);
      expect(
        screen.queryByText(/Couldn't confirm availability/),
      ).not.toBeInTheDocument();
      await act(async () =>
        heldSettings.resolve(json(504, { error: { code } })),
      );
      await assertTwoLines(
        `Couldn't confirm availability — tried ${checkedTime}`,
        failureLine,
        "Sandbox creation check",
      );
      expect(newSandbox()).toBeVisible();
      expect(newSandbox()).toBeDisabled();
      expect(list).toHaveBeenCalledTimes(2);
      expect(settings).toHaveBeenCalledTimes(2);
    } finally {
      createOwner.mockRestore();
      await act(async () => {
        heldList.resolve(json(200, sizeBlocked()));
        heldSettings.resolve(json(504, { error: { code } }));
      });
    }
  });

  it("L026 L027 keeps a paused check pending and clears cancellation without publishing a result", async () => {
    const list = vi.fn(() => json(200, offList()));
    const { off, queryClient } = await openPage(routeReads(list));
    const control = checkControl();
    act(() => control.focus());
    const wasOnline = onlineManager.isOnline();
    try {
      await act(async () => onlineManager.setOnline(false));
      await check(off);
      await waitFor(() =>
        expect(queryClient.getQueryState(listKey)?.fetchStatus).toBe("paused"),
      );
      const busy = screen.getByRole("button", { name: "Checking…" });
      expect(busy).toHaveAttribute("aria-busy", "true");
      expect(busy).toHaveFocus();
      expect(busy).toBeEnabled();
      expect(busy).toHaveAttribute("aria-disabled", "true");
      expect(off.getByText(heldCause)).toBeVisible();
      expect(
        screen.queryByText(/ — (?:checked|tried) /),
      ).not.toBeInTheDocument();
      await act(async () => fireEvent.click(busy));
      expect(list).toHaveBeenCalledTimes(1);
      await act(() => queryClient.cancelQueries({ queryKey: listKey }));
      expect(
        await screen.findByRole("button", { name: "Check again" }),
      ).toBeVisible();
      expect(
        screen.queryByText(/ — (?:checked|tried) /),
      ).not.toBeInTheDocument();
    } finally {
      await act(async () => onlineManager.setOnline(wasOnline));
    }
  });

  it("L024 L027 L029 distinguishes three same-second completions and preserves their time through an equivalent poll", async () => {
    let answer = offList();
    const list = vi.fn(() => json(200, answer));
    const { off, queryClient } = await openPage(routeReads(list));
    await waitFor(() =>
      expect(
        off.getByRole("status", { name: "Sandboxes availability check" }),
      ).toHaveTextContent(`Last checked ${initialTime}`),
    );
    const next = "Check again after your deployment admin connects a host.";
    const suffixes = ["", " (again)", " (check 3 this second)"];
    for (const suffix of suffixes) {
      await check(off);
      await assertTwoLines(`Still off — checked ${checkedTime}${suffix}`, next);
    }
    expect(list).toHaveBeenCalledTimes(4);

    vi.setSystemTime(new Date("2026-11-27T14:32:25Z"));
    await act(() =>
      queryClient.refetchQueries({ queryKey: listKey, exact: true }),
    );
    await assertTwoLines(
      `Still off — checked ${checkedTime}${suffixes[2]}`,
      next,
    );
    answer = offList(maintenance);
    await act(() =>
      queryClient.refetchQueries({ queryKey: listKey, exact: true }),
    );
    expect(await screen.findByText(maintenance)).toBeVisible();
    expect(screen.queryByText(/Still off — checked/)).not.toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(6);
  });
});

describe("Phase 2D gate — banner check attempts", () => {
  // SPEC l.1466/l.1468 and KNOWN LIMIT 5: keep the legacy banner's call
  // contract at 2A; repeat the sibling-cancellation case via its button at 2D.
  it.todo(
    "L026 banner Check again drives the list coordinator and reports the required Settings failure despite a cancelled list read",
  );
});
