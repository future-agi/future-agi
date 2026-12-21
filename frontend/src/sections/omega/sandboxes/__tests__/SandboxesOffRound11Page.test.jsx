import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import SandboxesListPage from "../SandboxesListPage";
import { CAPS_V2, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

let role = "Admin";
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role }),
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

const OFF_CODE = "sandboxes_unavailable";
const at = "2026-11-27T14:32:15.100Z";
const offList = (canEdit = true) => ({
  schemaVersion: "omega-workspace-sandboxes/v1",
  sandboxes: [],
  caps: {
    ...CAPS_V2,
    settings: { canEdit },
    createRefusal: { field: "deployment", code: OFF_CODE },
  },
});

function listClient(
  fetchImpl,
  mintAssertion = async () => ({ token: "test" }),
) {
  return createOmegaClient({
    basePath: "/omega/api",
    fetchImpl,
    mintAssertion,
  });
}

const wire503 = (message) => json(503, { error: { code: OFF_CODE, message } });

async function openOff(api, cause = "HOST") {
  const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
  const off = await recoveryPanel(cause);
  const refresh = () =>
    act(() =>
      queryClient.refetchQueries({ queryKey: sandboxKeys.list("ws-a") }),
    );
  return { off, refresh };
}

async function check(off, outcome) {
  vi.setSystemTime(new Date(at));
  await act(async () =>
    fireEvent.click(off.getByRole("button", { name: "Check again" })),
  );
  return waitFor(
    () => {
      const result = off.getByRole("status", {
        name: "Sandboxes availability check",
      });
      expect(result).toHaveAttribute("data-testid", "recovery-check-result");
      expect(result).toHaveAttribute("data-outcome", outcome);
      return result;
    },
    { timeout: 5000 },
  );
}

const oldResult = /checked just now/i;
const hostNext = "Check again after your deployment admin connects a host.";
const checkFailed = "The check didn't complete. Try again in a moment.";
const serviceStatus = "Status: 503 — unavailable";

function expectResultLines(result, first, second) {
  expect(
    Array.from(result.querySelectorAll("p"), (line) => line.textContent),
  ).toEqual([first, second]);
}

function openPreview(off) {
  const disclosure = off.getByRole("button", {
    name: "Show what will be copied",
  });
  expect(disclosure).toHaveAttribute("data-testid", "recovery-preview-toggle");
  fireEvent.click(disclosure);
  const preview = off.getByTestId("recovery-preview");
  expect(preview).toBeVisible();
  return preview;
}

function diagnosticRows(preview) {
  return Array.from(preview.querySelectorAll("dl > dt"), (term) => {
    const description = term.nextElementSibling;
    expect(term).toBeVisible();
    expect(description.tagName).toBe("DD");
    expect(description).toBeVisible();
    return `${term.textContent}: ${description.textContent}`;
  });
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  vi.setSystemTime(new Date("2026-11-27T14:32:05.000Z"));
});

afterEach(() => {
  vi.useRealTimers();
  delete navigator.clipboard;
});

it("shows a timed finding rather than a relative check message", async () => {
  const { off } = await openOff(
    createSandboxesApi(listClient(() => json(200, offList()))),
  );
  const result = await check(off, "same");
  expect(result).toHaveAttribute("aria-live", "polite");
  expectResultLines(result, `Still off — checked ${checkedTime}`, hostNext);
  expect(off.getByText(hostSentence, { exact: true })).toBeVisible();
  expect(off.queryByText(oldResult)).not.toBeInTheDocument();
});

it.each([
  ["a 400 reply", 400, checkFailed],
  ["a 500 reply", 500, checkFailed],
  [
    "a 504 reply",
    504,
    "The server didn't get an answer in time. Try again in a moment.",
  ],
  [
    "a timeout without a reply",
    new DOMException("Timed out", "TimeoutError"),
    "The check took too long. Try again in a moment.",
  ],
  [
    "a network error",
    new TypeError("Failed to fetch"),
    "Your browser couldn't reach the server. Check your connection, then try again.",
  ],
  [
    "a refused session exchange",
    { statusCode: 403, code: "session_exchange_refused" },
    "Your sign-in doesn't have access to finish this check. Ask your workspace admin (an Owner or Admin of Acme Labs) to check your access to Sandboxes.",
  ],
])(
  "keeps the off answer and explains %s during a check",
  async (_name, error, next) => {
    const fetchImpl = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList()));
    const mintAssertion = error.statusCode
      ? createAssertionMinter({
          post: vi
            .fn()
            .mockResolvedValueOnce({
              data: { tokenType: "Bearer", accessToken: "omega_delegate_test" },
            })
            .mockRejectedValueOnce(error),
        })
      : undefined;
    const client = listClient(fetchImpl, mintAssertion);
    let api = createSandboxesApi(client);
    if (typeof error === "number") {
      // Keep each allowed retry on the same HTTP outcome.
      fetchImpl.mockImplementation(() =>
        json(error, { error: { code: "read_failed" } }),
      );
    } else if (error.name === "TimeoutError") {
      // Inject the named timeout at the adapter seam. The shared client
      // normalizes fetch rejections to network_error before that seam.
      const omegaJson = vi
        .fn(client.omegaJson)
        .mockImplementationOnce(client.omegaJson)
        .mockImplementationOnce(async (_path, { onSend }) => {
          onSend();
          throw error;
        });
      api = createSandboxesApi({ omegaJson });
    } else if (!mintAssertion) {
      fetchImpl.mockRejectedValue(error);
    }

    const { off } = await openOff(api);
    const result = await check(off, "failed");
    expect(off.getByText("No sandbox host is connected.")).toBeVisible();
    expectResultLines(
      result,
      `Couldn't confirm availability — tried ${checkedTime}`,
      next,
    );
    expect(off.queryByText(oldResult)).not.toBeInTheDocument();
  },
);

it("removes a host finding when a background read shows a newer 503", async () => {
  const list = vi.fn(() => json(200, offList()));
  const { off, refresh } = await openOff(createSandboxesApi(listClient(list)));
  expectResultLines(
    await check(off, "same"),
    `Still off — checked ${checkedTime}`,
    hostNext,
  );
  list.mockImplementation(() => wire503("Service unavailable."));
  await refresh();
  const service = await waitFor(() => recoveryPanel("SERVICE"));
  const visibleStatus = service.getByTestId("recovery-visible-status");
  expect(visibleStatus).toBe(service.getByText(serviceStatus, { exact: true }));
  expect(visibleStatus).toBeVisible();
  expectNoPublishedResult(service);
  expect(service.queryByText(hostSentence)).not.toBeInTheDocument();
});

it("keeps the latest off answer even when a failed re-read carries older data", async () => {
  const writeText = clipboardSpy();
  const list = vi
    .fn()
    .mockImplementationOnce(() => json(200, offList()))
    .mockImplementationOnce(() => wire503("Service unavailable."))
    .mockImplementation(() => json(500, { error: { code: "read_failed" } }));
  const { refresh } = await openOff(createSandboxesApi(listClient(list)));
  await refresh();
  expect(await screen.findByText(serviceStatus, { exact: true })).toBeVisible();
  const off = await recoveryPanel("SERVICE");
  const result = await check(off, "failed");
  expectResultLines(
    result,
    `Couldn't confirm availability — tried ${checkedTime}`,
    checkFailed,
  );
  expect(off.getByText(serviceStatus, { exact: true })).toBeVisible();
  expect(
    off.queryByText("No sandbox host is connected."),
  ).not.toBeInTheDocument();

  const preview = openPreview(off);
  expect(within(preview).getByText("For: your deployment admin")).toBeVisible();
  const rows = serviceDetails(initialTime);
  expect(diagnosticRows(preview)).toEqual(
    rows.filter((row) => row !== serviceStatus),
  );
  await act(async () =>
    fireEvent.click(
      off.getByRole("button", {
        name: "Copy details for your deployment admin",
      }),
    ),
  );
  expect(writeText).toHaveBeenCalledExactlyOnceWith(rows.join("\n"));
});

it("does not pass the client fallback off as a server message", async () => {
  vi.setSystemTime(new Date(at));
  const { off } = await openOff(
    createSandboxesApi(listClient(() => wire503())),
    "SERVICE",
  );
  expect(off.getByText(serviceStatus, { exact: true })).toBeVisible();
  const preview = openPreview(off);
  expect(preview).not.toHaveTextContent("Server message");
  expect(diagnosticRows(preview)).toContain(`Checked at: ${checkedTime}`);
  const writeText = clipboardSpy();
  await act(async () =>
    fireEvent.click(
      off.getByRole("button", {
        name: "Copy details for your deployment admin",
      }),
    ),
  );
  expect(writeText).toHaveBeenCalledTimes(1);
  const [[bytes]] = writeText.mock.calls;
  expect(bytes).not.toContain("Server message:");
  expect(bytes).toContain(`Checked at: ${checkedTime}`);
});

it.each([
  [
    "deployment admin",
    "Admin",
    () => wire503("Service unavailable."),
    "Copy details for your deployment admin",
    "Request copied. Paste it to your deployment admin.",
  ],
  [
    "workspace admin",
    "Member",
    () => json(200, offList(false)),
    "Copy request for your workspace admin",
    "Request copied. Paste it to your workspace admin.",
  ],
])(
  "names the %s in the preview, copy action and confirmation",
  async (recipient, viewerRole, list, label, toast) => {
    role = viewerRole;
    try {
      const writeText = clipboardSpy();
      const service = recipient === "deployment admin";
      const { off } = await openOff(
        createSandboxesApi(listClient(list)),
        service ? "SERVICE" : "HOST",
      );
      const copy = off.getByRole("button", { name: label, exact: true });
      expect(copy).toHaveAttribute(
        "data-testid",
        `recovery-action-${service ? "copy-details" : "copy-request"}`,
      );
      const preview = openPreview(off);
      expect(
        within(preview).getByText(`For: your ${recipient}`, { exact: true }),
      ).toBeVisible();
      let copyText;
      if (service) {
        const rows = serviceDetails(initialTime);
        expect(diagnosticRows(preview)).toEqual(
          rows.filter((row) => row !== serviceStatus),
        );
        expect(off.getByTestId("recovery-visible-status")).toBe(
          off.getByText(serviceStatus, { exact: true }),
        );
        copyText = rows.join("\n");
      } else {
        copyText = preview.querySelector("pre").textContent;
        expect(copyText).toBe(hostRequest(true));
      }
      await act(async () => fireEvent.click(copy));
      expect(writeText).toHaveBeenCalledExactlyOnceWith(copyText);
      expect(off.getByTestId("recovery-copy-status")).toBe(
        off.getByText(toast, { exact: true }),
      );
      expect(off.getByTestId("recovery-copy-status")).toBeVisible();
    } finally {
      role = "Admin";
    }
  },
);

const initialTime = "27 Nov 2026, 14:32:05 UTC";
const checkedTime = "27 Nov 2026, 14:32:15 UTC";
const hostSentence = "No sandbox host is connected.";
const adminCopy = "Copy request for your deployment admin";
const memberCopy = "Copy request for your workspace admin";
const hostRequest = (member = false) =>
  [
    "Workspace: Acme Labs",
    hostSentence,
    `${member ? "Please pass this to the deployment admin and ask them to" : "Please"} connect a sandbox host to this deployment.`,
    `Checked at: ${initialTime}`,
  ].join("\n");

function serviceDetails(time) {
  return [
    "Workspace: Acme Labs",
    "What was checked: Sandboxes availability",
    "Finding: We don't know what's preventing Sandboxes from opening.",
    serviceStatus,
    "Version: Not reported by the server",
    "Possible explanation: This deployment may be running an older version. This check did not confirm that.",
    `Checked at: ${time}`,
    "Requested change: Please check Sandboxes and restore access.",
  ];
}

function json(status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function wireListPage(list, settings = vi.fn()) {
  const sends = [];
  const client = createOmegaClient({
    basePath: "/omega/api",
    mintAssertion: async () => ({ token: "test" }),
    fetchImpl: (url, { method }) => {
      const path = url.replace(/^\/omega\/api/, "");
      sends.push([method, path]);
      if (method === "GET" && path === sandboxRoutes.list()) return list();
      if (method === "GET" && path === sandboxRoutes.settings())
        return settings();
      throw new Error(`Unexpected test request: ${method} ${path}`);
    },
  });
  return {
    ...renderSandboxes(<SandboxesListPage />, {
      api: createSandboxesApi(client),
    }),
    sends,
  };
}

const listGet = ["GET", sandboxRoutes.list()];
const settingsGet = ["GET", sandboxRoutes.settings()];
async function recoveryPanel(cause = "HOST") {
  const panel = await screen.findByTestId("sandboxes-recovery");
  expect(panel).toHaveAttribute("data-cause", cause);
  expect(screen.queryByTestId("sandboxes-unavailable")).not.toBeInTheDocument();
  return within(panel);
}

function expectNoPublishedResult(off) {
  const slot = off.getByTestId("recovery-check-result");
  expect(slot).toHaveAttribute("data-outcome", "");
  expect(slot).not.toHaveTextContent(/ — (checked|tried) /);
}

function expectNoSettingsAction() {
  expect(screen.queryByRole("link", { name: /settings/i })).toBeNull();
  expect(screen.queryByRole("button", { name: /settings/i })).toBeNull();
  expect(screen.queryByTestId("recovery-action-open-settings")).toBeNull();
}

async function resultWith(text, name = "Sandboxes availability check") {
  return waitFor(() => {
    const result = screen.getByRole("status", { name });
    expect(result).toHaveTextContent(text);
    return result;
  });
}
const sizeReason = "Can't create sandboxes: no usable size is available.";

function sizeBlock(canEdit) {
  return {
    ...offList(canEdit),
    caps: {
      ...offList(canEdit).caps,
      defaultSize: "large",
      sizes: CAPS_V2.sizes
        .filter(({ id }) => ["small", "large"].includes(id))
        .map((size) => ({
          ...size,
          available: false,
          refusedBy: size.id === "small" && canEdit ? "workspace" : "host",
          reason:
            size.id === "large"
              ? "The container host has 3.8 GB of memory; this size needs 4 GB."
              : undefined,
        })),
      createRefusal: { field: "size", code: OFF_CODE },
    },
  };
}

function watchReplacement(container) {
  const states = [];
  const sample = () => {
    const text = container.textContent;
    if (text.includes(hostSentence)) return;
    const state = [
      text.includes(sizeReason),
      text.includes(`Availability changed — checked ${checkedTime}`),
      within(container).queryByTestId("recovery-action-copy-request") !==
        null ||
        within(container).queryByRole("button", { name: adminCopy }) !== null,
    ];
    if (JSON.stringify(state) !== JSON.stringify(states.at(-1)))
      states.push(state);
  };
  const observer = new MutationObserver(sample);
  observer.observe(container, {
    childList: true,
    characterData: true,
    subtree: true,
  });
  return { states, disconnect: () => observer.disconnect() };
}

function clipboardSpy() {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
  return writeText;
}

describe("Phase 2A list recovery", () => {
  afterEach(() => {
    role = "Admin";
  });

  it.each([
    [
      "upgrade",
      "Sandboxes are paused during an upgrade.",
      "Still unavailable",
      "Try again after the upgrade finishes.",
    ],
    [
      "missing host",
      null,
      "Still off",
      "Check again after your deployment admin connects a host.",
    ],
  ])(
    "L013 L015 L016 L017 L024 L031 keeps Copy primary and shows only the timed outcome and next step for %s",
    async (_cause, reason, outcome, next) => {
      const answer = offList();
      answer.caps.createRefusal.reason = reason;
      const { sends } = wireListPage(() => json(200, answer));
      const off = await recoveryPanel(reason ? "REASON" : "HOST");
      await act(async () => {
        vi.setSystemTime(new Date(at));
        fireEvent.click(off.getByRole("button", { name: "Check again" }));
      });
      const result = await resultWith(`${outcome} — checked ${checkedTime}`);
      expect(result).toBe(off.getByTestId("recovery-check-result"));
      expect(result).toHaveAttribute("data-outcome", "same");
      expectResultLines(result, `${outcome} — checked ${checkedTime}`, next);
      expect(result.textContent).toBe(
        `${outcome} — checked ${checkedTime}${next}`,
      );
      const actions = off.getByTestId("recovery-actions");
      const copy = within(actions).getByRole("button", { name: adminCopy });
      expect([...actions.querySelectorAll(".MuiButton-contained")]).toEqual([
        copy,
      ]);
      expect(off.getByTestId("recovery-preview-toggle")).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(off.queryByTestId("recovery-preview")).not.toBeInTheDocument();
      expect(sends).toEqual([listGet, listGet]);
    },
  );

  it("L024 L027 retains a scoped one-line result when the list becomes available", async () => {
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList()))
      .mockImplementationOnce(() => json(200, { ...offList(), caps: CAPS_V2 }));
    const { sends } = wireListPage(list);
    const off = await recoveryPanel();
    await act(async () => {
      vi.setSystemTime(new Date(at));
      fireEvent.click(off.getByRole("button", { name: "Check again" }));
    });
    expect(await screen.findByTestId("sandboxes-empty")).toBeVisible();
    const result = await resultWith(
      /^The sandbox list is available — checked 27 Nov 2026, 14:32:15 UTC$/,
    );
    expect(result).toBeVisible();
    expect(screen.queryByTestId("sandboxes-recovery")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("sandboxes-unavailable"),
    ).not.toBeInTheDocument();
    expect(sends).toEqual([listGet, listGet]);
  });

  it("L027 holds the original host model and draft until the single Settings read confirms the size block", async () => {
    const writeText = clipboardSpy();
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList()))
      .mockImplementation(() => json(200, sizeBlock(true)));
    const heldSettings = Promise.withResolvers();
    const settings = vi.fn(() => heldSettings.promise);
    const { container, sends } = wireListPage(list, settings);
    const off = await recoveryPanel();
    expect(off.getByText(hostSentence)).toBeVisible();
    const watcher = watchReplacement(container);
    try {
      vi.setSystemTime(new Date("2026-11-27T14:32:10Z"));
      await act(async () =>
        fireEvent.click(off.getByRole("button", { name: "Check again" })),
      );
      await waitFor(() => expect(settings).toHaveBeenCalledTimes(1));
      expect(screen.getByRole("button", { name: "Checking…" })).toBeVisible();
      expect(off.getByText(hostSentence)).toBeVisible();
      expectNoPublishedResult(off);
      expect(screen.getByTestId("sandboxes-recovery")).not.toHaveTextContent(
        / — (checked|tried) /,
      );
      expect(screen.queryByText(sizeReason)).not.toBeInTheDocument();
      await act(async () =>
        fireEvent.click(off.getByRole("button", { name: adminCopy })),
      );
      expect(writeText).toHaveBeenCalledExactlyOnceWith(hostRequest());
      expect(sends).toEqual([listGet, listGet, settingsGet]);
      expect(watcher.states).toEqual([]);

      vi.setSystemTime(new Date(at));
      await act(async () => {
        heldSettings.resolve(
          json(
            200,
            settingsView({
              settings: { sizes: ["large"], defaultSize: "large" },
              caps: sizeBlock(true).caps,
            }),
          ),
        );
      });
      const changed = await resultWith(
        `Availability changed — checked ${checkedTime}`,
        "Sandbox creation check",
      );
      expect(changed).toBeVisible();
      expect(
        screen.getByRole("button", { name: "New sandbox" }),
      ).toHaveAccessibleDescription(sizeReason);
      expect(screen.queryByText(hostSentence)).not.toBeInTheDocument();
      expect(watcher.states).toEqual([[true, true, false]]);
      expect(sends).toEqual([listGet, listGet, settingsGet]);
    } finally {
      watcher.disconnect();
    }
  });

  it("L026 L035 confirms a size block after expected member denial without exposing Settings", async () => {
    role = "Member";
    const writeText = clipboardSpy();
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList(false)))
      .mockImplementationOnce(() => json(200, sizeBlock(false)));
    const { sends } = wireListPage(list, () =>
      json(403, { error: { code: "role_forbidden" } }),
    );
    const off = await recoveryPanel();
    expect(off.getByText(hostSentence)).toBeVisible();
    expectNoSettingsAction();
    await act(async () =>
      fireEvent.click(off.getByRole("button", { name: memberCopy })),
    );
    expect(writeText).toHaveBeenCalledExactlyOnceWith(hostRequest(true));
    vi.setSystemTime(new Date(at));
    await act(async () =>
      fireEvent.click(off.getByRole("button", { name: "Check again" })),
    );
    expect(
      await resultWith(
        `Availability changed — checked ${checkedTime}`,
        "Sandbox creation check",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(/Couldn't confirm availability/),
    ).not.toBeInTheDocument();
    expectNoSettingsAction();
    expect(screen.getByRole("button", { name: "New sandbox" })).toBeDisabled();
    expect(sends).toEqual([listGet, listGet, settingsGet]);
  });

  it("L144 replaces the host diagnosis and preserves the changed result with one current diagnostic", async () => {
    const writeText = clipboardSpy();
    const list = vi
      .fn()
      .mockImplementationOnce(() => json(200, offList()))
      .mockImplementationOnce(() => json(503, { error: { code: OFF_CODE } }));
    const { sends } = wireListPage(list);
    const off = await recoveryPanel();
    vi.setSystemTime(new Date(at));
    await act(async () =>
      fireEvent.click(off.getByRole("button", { name: "Check again" })),
    );
    const result = await resultWith(
      `Availability changed — checked ${checkedTime}`,
    );
    const service = await recoveryPanel("SERVICE");
    expect(result).toBe(service.getByTestId("recovery-check-result"));
    expect(result).toHaveAttribute("data-outcome", "changed");
    expectResultLines(
      result,
      `Availability changed — checked ${checkedTime}`,
      "Share the details with your deployment admin.",
    );
    expect(service.queryByText(hostSentence)).not.toBeInTheDocument();
    const copy = service.getByRole("button", {
      name: "Copy details for your deployment admin",
    });
    const visibleStatus = service.getByTestId("recovery-visible-status");
    expect(visibleStatus).toHaveTextContent(serviceStatus);
    expect(visibleStatus).toBeVisible();
    expect(
      visibleStatus.compareDocumentPosition(copy) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const preview = openPreview(service);
    expect(
      within(preview).getByText("For: your deployment admin"),
    ).toBeVisible();
    expect(preview).not.toHaveTextContent(/Status|503/);
    expect(service.getAllByText(serviceStatus)).toEqual([visibleStatus]);
    const rows = serviceDetails(checkedTime);
    expect(diagnosticRows(preview)).toEqual(
      rows.filter((row) => row !== serviceStatus),
    );
    await act(async () => fireEvent.click(copy));
    expect(writeText).toHaveBeenCalledExactlyOnceWith(rows.join("\n"));
    expect(sends).toEqual([listGet, listGet]);
  });
});
