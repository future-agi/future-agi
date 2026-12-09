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

import { SELF_HOST_DOCS } from "src/sections/omega/hub/components/UploadsUnavailable";
import { createOmegaClient } from "src/sections/omega/shared";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { sandboxKeys } from "../api/queries";
import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session } from "./session-mock";

// The viewer's roles, as the frontend's AuthContext gives them: an org Owner,
// so the 503 path (no data to say) reads the admin off state with Check again.
const reader = { user: { organization_role: "Owner" }, role: null };
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => reader,
  useSafeAuthContext: () => reader,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: "Acme Labs",
    currentWorkspaceName: "acme-labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const SCHEMA = "omega-workspace-sandboxes/v1";
const LEGACY_OFF = "sandboxes-unavailable";
const LIST_RECOVERY = "sandboxes-recovery";
// Settings still uses the legacy Check again copy.
const STILL_OFF = /Checked the Sandboxes service on .* UTC/;
const CHECK_TIME = Date.UTC(2026, 10, 27, 14, 32, 15);
const OFF_RESPONSE = () =>
  new Response(
    JSON.stringify({
      error: {
        code: "sandboxes_unavailable",
        message: "Sandboxes are not enabled on this deployment.",
      },
    }),
    { status: 503, headers: { "content-type": "application/json" } },
  );
// R6B: the refusal's next step names what Settings can do, or who decides.
const ADMIN_TEMPLATES =
  "You can offer a template this deployment can run in Sandbox settings.";
// R7: "the person who runs this deployment", not "whoever".
const DEPLOYMENT_TEMPLATES =
  "the person who runs Future AGI for your organization, often your IT or platform team";
const SETTINGS_PATH = "/dashboard/settings/sandboxes";
const TEMPLATES_CARD_ID = "sandbox-settings-templates";

/** A synthetic refusal without HTTP provenance. */
const offError = () =>
  new OmegaError({
    state: "unavailable",
    status: 503,
    code: "sandboxes_unavailable",
    message: "Sandboxes are not enabled on this deployment.",
  });

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/**
 * A fetcher that answers each call from the next deferred handed to it, so a
 * test holds a read open as long as it likes.
 */
function heldFetcher() {
  const calls = [];
  const fn = vi.fn(() => {
    const call = deferred();
    calls.push(call);
    return call.promise;
  });
  return { fn, calls, last: () => calls[calls.length - 1] };
}

function heldOffRead(method, { confirmed = method === "list" } = {}) {
  const fetcher = heldFetcher();
  const api = confirmed
    ? createSandboxesApi(
        createOmegaClient({
          basePath: "/omega/api",
          fetchImpl: fetcher.fn,
          mintAssertion: async () => ({ token: "test" }),
        }),
      )
    : fakeApi({ [method]: fetcher.fn });
  const answerOff = () => {
    const call = fetcher.last();
    if (confirmed) call.resolve(OFF_RESPONSE());
    else call.reject(offError());
    return call.promise.catch(() => {});
  };
  return { api, fetcher, answerOff };
}

/**
 * Records, from the moment it starts, whether loading rows were ever added to
 * the page or the off state was ever taken off it, mutation by mutation, so a
 * flash that comes and goes between two checks is still caught.
 */
function watchOffState(offTestId) {
  const seen = { loading: false, offRemoved: false, fallback: false };
  const has = (node, testId) =>
    node.nodeType === 1 &&
    (node.matches(`[data-testid="${testId}"]`) ||
      Boolean(node.querySelector(`[data-testid="${testId}"]`)));
  const recordMutations = (records) => {
    records.forEach((record) => {
      record.addedNodes.forEach((node) => {
        if (has(node, "sandbox-loading")) seen.loading = true;
        if (offTestId === LIST_RECOVERY && has(node, LEGACY_OFF))
          seen.fallback = true;
      });
      record.removedNodes.forEach((node) => {
        if (has(node, offTestId)) seen.offRemoved = true;
      });
    });
  };
  const observer = new MutationObserver(recordMutations);
  observer.observe(document.body, { childList: true, subtree: true });
  const check = () => {
    if (screen.queryByTestId("sandbox-loading")) seen.loading = true;
    if (!screen.queryByTestId(offTestId)) seen.offRemoved = true;
    if (offTestId === LIST_RECOVERY && screen.queryByTestId(LEGACY_OFF))
      seen.fallback = true;
  };
  return {
    seen,
    check,
    stop: () => {
      recordMutations(observer.takeRecords());
      observer.disconnect();
    },
  };
}

/** Lets the query settle its dispatches and React commit them. */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

const refused = (field, caps = {}) => ({
  ...CAPS_V2,
  settings: { canEdit: true },
  createRefusal: {
    field,
    code: "sandboxes_unavailable",
    reason: "No template on offer can run in this workspace.",
  },
  ...caps,
});

/** The settings read, with the operator offering only `templates`. */
const settingsOffering = (caps, templates) => {
  const view = settingsView({ caps, canEdit: true });
  return { ...view, operator: { ...view.operator, templates } };
};

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  reader.user = { organization_role: "Owner" };
  reader.role = null;
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(async () => undefined) },
    configurable: true,
  });
});
// No vi.restoreAllMocks(): it would also strip setupTests' matchMedia mock.
afterEach(() => {
  vi.clearAllMocks();
});

describe("The 503 off state holds through a read again", () => {
  it.each([
    ["list", () => <SandboxesListPage />, "list"],
    ["Settings", () => <SandboxSettingsPage />, "settings"],
  ])(
    "R6-503-CHECK-AGAIN: on the %s, Check again keeps the off state mounted and says it is still off",
    async (_name, page, method) => {
      const isList = method === "list";
      const offTestId = isList ? LIST_RECOVERY : LEGACY_OFF;
      const { api, fetcher, answerOff } = heldOffRead(method);
      renderSandboxes(page(), { api });
      await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
      await act(answerOff);
      await screen.findByTestId(offTestId);
      const state = expectOffPanel(method);
      expect(screen.queryByTestId("sandbox-loading")).toBeNull();

      const watch = watchOffState(offTestId);
      try {
        const panel = within(state);
        const check = panel.getByRole("button", { name: "Check again" });
        act(() => check.focus());
        fireEvent.click(check);
        await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(2));
        // The read is in flight: the off state stays, with no loading rows.
        for (let tick = 0; tick < 5; tick += 1) {
          await flush();
          watch.check();
        }
        const busy = within(screen.getByTestId(offTestId)).getByRole("button", {
          name: /Checking…/,
        });
        if (isList) {
          expect(busy).toHaveAttribute("aria-busy", "true");
          expect(busy).toHaveAttribute("aria-disabled", "true");
          expect(busy).toHaveFocus();
          const result = panel.getByRole("status", {
            name: "Sandboxes availability check",
          });
          expect(result).toBe(panel.getByTestId("recovery-check-result"));
          expect(result).toHaveAttribute("data-outcome", "");
          expect(result).not.toHaveTextContent(/ — (?:checked|tried) /);
          fireEvent.click(busy);
          await flush();
          expect(fetcher.fn).toHaveBeenCalledTimes(2);

          const clock = vi.spyOn(Date, "now").mockReturnValue(CHECK_TIME);
          try {
            await act(answerOff);
            await waitFor(() =>
              expect(result).toHaveAttribute("data-outcome", "same"),
            );
            expect(
              Array.from(
                result.querySelectorAll("p"),
                (line) => line.textContent,
              ),
            ).toEqual([
              "Still unavailable — checked 27 Nov 2026, 14:32:15 UTC",
              "Share the details with your deployment admin.",
            ]);
            expect(check).toHaveFocus();
            expectOffPanel(method);
          } finally {
            clock.mockRestore();
          }
        } else {
          expect(busy).toBeDisabled();
          await act(answerOff);
          expect(
            await within(screen.getByTestId(LEGACY_OFF)).findByText(STILL_OFF),
          ).toBeInTheDocument();
        }
        watch.check();
      } finally {
        watch.stop();
      }
      expect(watch.seen.loading).toBe(false);
      expect(watch.seen.offRemoved).toBe(false);
      if (isList) expect(watch.seen.fallback).toBe(false);
    },
  );
});

function expectOffPanel(method) {
  const state = screen.getByTestId(
    method === "list" ? LIST_RECOVERY : LEGACY_OFF,
  );
  expect(state).toBeInTheDocument();
  if (method !== "list") return state;

  expect(state).toHaveAttribute("data-cause", "SERVICE");
  expect(screen.queryByTestId(LEGACY_OFF)).not.toBeInTheDocument();
  const panel = within(state);
  expect(
    panel.getByRole("heading", { level: 2, name: "Sandboxes are unavailable" }),
  ).toBeVisible();
  const status = panel.getByTestId("recovery-visible-status");
  expect(status).toBeVisible();
  expect(status).toHaveTextContent(/^Status: 503 — unavailable$/);
  expect(
    panel.getByText("We don't know what's preventing Sandboxes from opening."),
  ).toBeVisible();
  return state;
}

function expectBlockedEntry(reason) {
  const entry = screen.getByRole("button", { name: "New sandbox" });
  expect(entry).toBeDisabled();
  expect(entry).toHaveAccessibleDescription(reason);
  expect(screen.getByText(reason, { exact: true })).toBeVisible();
  fireEvent.click(entry);
  expect(screen.queryByTestId("create-sandbox-drawer")).toBeNull();
}

describe("A poll while off never flickers", () => {
  it.each([
    ["list", () => <SandboxesListPage />, "list", sandboxKeys.list("ws-a")],
    [
      "Settings",
      () => <SandboxSettingsPage />,
      "settings",
      sandboxKeys.settings("ws-a"),
    ],
  ])(
    "R6-503-POLL-NO-FLICKER: on the %s, a refetch with no data shows no loading rows while in flight or after",
    async (_name, page, method, queryKey) => {
      const { api, fetcher, answerOff } = heldOffRead(method);
      const { queryClient } = renderSandboxes(page(), { api });
      await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
      await act(answerOff);
      const offTestId = method === "list" ? LIST_RECOVERY : LEGACY_OFF;
      await screen.findByTestId(offTestId);
      expectOffPanel(method);

      const watch = watchOffState(offTestId);
      try {
        let refetch;
        act(() => {
          // What the list's poll does on each tick.
          refetch = queryClient.refetchQueries({ queryKey });
        });
        await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(2));
        for (let tick = 0; tick < 5; tick += 1) {
          await flush();
          watch.check();
          expectOffPanel(method);
        }
        await act(async () => {
          await answerOff();
          await refetch;
        });
        await flush();
        watch.check();
        expectOffPanel(method);
      } finally {
        watch.stop();
      }
      expect(watch.seen.loading).toBe(false);
      expect(watch.seen.offRemoved).toBe(false);
      if (method === "list") expect(watch.seen.fallback).toBe(false);
    },
  );

  it.each([
    ["list", () => <SandboxesListPage />, "list", sandboxKeys.list("ws-a")],
    [
      "Settings",
      () => <SandboxSettingsPage />,
      "settings",
      sandboxKeys.settings("ws-a"),
    ],
  ])(
    "R6-503-OFFLINE: on the %s, a read paused while the browser is offline keeps the off state",
    async (_name, page, method, queryKey) => {
      const { api, fetcher, answerOff } = heldOffRead(method);
      const create = vi.spyOn(api, "create");
      const { queryClient } = renderSandboxes(page(), { api });
      await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
      await act(answerOff);
      const offTestId = method === "list" ? LIST_RECOVERY : LEGACY_OFF;
      await screen.findByTestId(offTestId);
      expectOffPanel(method);

      const watch = watchOffState(offTestId);
      try {
        act(() => {
          onlineManager.setOnline(false);
          // A poll tick (or Check again) while offline: the read is paused.
          queryClient.refetchQueries({ queryKey });
        });
        for (let tick = 0; tick < 5; tick += 1) {
          await flush();
          watch.check();
          expectOffPanel(method);
        }
        expect(queryClient.getQueryState(queryKey).fetchStatus).toBe("paused");
        expect(fetcher.fn).toHaveBeenCalledTimes(1);
        expect(screen.queryByTestId("sandboxes-empty")).toBeNull();
        if (method === "list") {
          expectBlockedEntry(
            "Can't create sandboxes: Sandboxes are unavailable.",
          );
          expect(create).not.toHaveBeenCalled();
          expect(fetcher.fn).toHaveBeenCalledTimes(1);
        } else {
          expect(screen.queryByTestId("new-sandbox")).toBeNull();
        }

        // Back online, the paused read goes out and answers off again.
        act(() => onlineManager.setOnline(true));
        await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(2));
        expectOffPanel(method);
        await act(answerOff);
        await flush();
        watch.check();
        expectOffPanel(method);
      } finally {
        onlineManager.setOnline(true);
        watch.stop();
      }
      expect(watch.seen.loading).toBe(false);
      expect(watch.seen.offRemoved).toBe(false);
      if (method === "list") expect(watch.seen.fallback).toBe(false);
    },
  );

  it("keeps the fallback for an unverified list error when a read is paused offline", async () => {
    const { api, fetcher, answerOff } = heldOffRead("list", {
      confirmed: false,
    });
    const { queryClient } = renderSandboxes(<SandboxesListPage />, { api });
    const queryKey = sandboxKeys.list("ws-a");
    await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
    await act(answerOff);
    const off = within(await screen.findByTestId("sandboxes-unavailable"));
    try {
      act(() => {
        onlineManager.setOnline(false);
        queryClient.refetchQueries({ queryKey });
      });
      await waitFor(() =>
        expect(queryClient.getQueryState(queryKey).fetchStatus).toBe("paused"),
      );
      expect(fetcher.fn).toHaveBeenCalledTimes(1);
      expect(
        off.getByRole("heading", { name: "Couldn't show sandbox recovery." }),
      ).toBeVisible();
      expect(off.queryByText("Status: 503 — unavailable")).toBeNull();
      expect(off.queryByRole("button", { name: /^Copy / })).toBeNull();
      expectBlockedEntry(
        "Can't create sandboxes: availability could not be confirmed.",
      );
      expect(api.create).not.toHaveBeenCalled();
      act(() => onlineManager.setOnline(true));
      await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(2));
      await act(answerOff);
      await flush();
      expect(queryClient.getQueryState(queryKey).fetchStatus).toBe("idle");
    } finally {
      onlineManager.setOnline(true);
    }
  });

  it("R6-503-POLL-NO-FLICKER: once the host is connected, the remembered off state goes and the page shows", async () => {
    const fetcher = heldFetcher();
    const { queryClient } = renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: fetcher.fn }),
    });
    await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
    await act(async () => {
      fetcher.last().reject(offError());
      await fetcher.last().promise.catch(() => {});
    });
    await screen.findByTestId("sandboxes-unavailable");
    act(() => {
      queryClient.refetchQueries({ queryKey: sandboxKeys.list("ws-a") });
    });
    await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(2));
    await act(async () => {
      fetcher.last().resolve({
        schemaVersion: SCHEMA,
        sandboxes: [],
        caps: CAPS_V2,
      });
    });
    expect(await screen.findByTestId("sandboxes-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
  });

  it("R6-FIRST-LOAD: a first read that has not answered yet still shows loading rows", async () => {
    const fetcher = heldFetcher();
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({ list: fetcher.fn }),
    });
    await waitFor(() => expect(fetcher.fn).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("sandbox-loading")).toBeInTheDocument();
    expect(screen.queryByTestId("sandboxes-unavailable")).toBeNull();
    await act(async () => {
      fetcher.last().reject(offError());
      await fetcher.last().promise.catch(() => {});
    });
    expect(
      await screen.findByTestId("sandboxes-unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-loading")).toBeNull();
  });
});

describe("List, drawer and Settings read one template source", () => {
  it("R6-TEMPLATE-SOURCE: when Settings has no templates, the drawer points to the deployment admin", async () => {
    const caps = refused("template");
    const view = settingsOffering(caps, []);
    const api = () =>
      fakeApi({
        list: vi.fn(async () => ({
          schemaVersion: SCHEMA,
          sandboxes: [],
          caps,
        })),
        settings: vi.fn(async () => view),
      });
    const docsOnly = async (testId, actionTestId) => {
      // Settled: the settings read has answered.
      await waitFor(() =>
        expect(screen.getByTestId(testId)).toHaveTextContent(
          DEPLOYMENT_TEMPLATES,
        ),
      );
      await flush();
      const banner = screen.getByTestId(testId);
      expect(banner).toHaveTextContent(DEPLOYMENT_TEMPLATES);
      expect(banner).not.toHaveTextContent(ADMIN_TEMPLATES);
      const action = within(banner).getByTestId(actionTestId);
      expect(action).toHaveAttribute("href", SELF_HOST_DOCS);
      expect(action).toHaveTextContent("Learn more");
      expect(within(banner).queryByText("Open sandbox settings")).toBeNull();
      expect(within(banner).queryByText("Go to Templates")).toBeNull();
      expect(screen.getByTestId("location").getAttribute("data-hash")).toBe("");
    };

    const list = renderSandboxes(<SandboxesListPage />, { api: api() });
    await screen.findByTestId("sandboxes-create-refusal");
    await docsOnly(
      "sandboxes-create-refusal",
      "sandboxes-create-refusal-settings",
    );
    list.unmount();

    const drawer = renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: api() },
    );
    await flush();
    const drawerView = within(screen.getByTestId("create-sandbox-drawer"));
    expect(
      await drawerView.findByRole(
        "button",
        { name: "Copy request for your deployment admin" },
        { timeout: 5000 },
      ),
    ).toHaveClass("MuiButton-contained");
    expect(
      drawerView.queryByRole("button", { name: "Open sandbox settings" }),
    ).toBeNull();
    drawer.unmount();

    renderSandboxes(<SandboxSettingsPage />, { api: api() });
    await screen.findByTestId("sandbox-settings-refusal");
    await docsOnly(
      "sandbox-settings-refusal",
      "sandbox-settings-refusal-action",
    );
    expect(screen.queryByTestId("settings-templates")).toBeNull();
    expect(document.getElementById(TEMPLATES_CARD_ID)).toBeNull();
  });

  it("R6-TEMPLATE-SOURCE: a template the operator offers: all three lead to the Templates card, read from the settings query", async () => {
    const caps = refused("template");
    const view = settingsOffering(caps, ["base"]);
    const api = () =>
      fakeApi({
        list: vi.fn(async () => ({
          schemaVersion: SCHEMA,
          sandboxes: [],
          caps,
        })),
        settings: vi.fn(async () => view),
      });
    const toTemplates = async (testId, actionTestId, label) => {
      await waitFor(() =>
        expect(
          within(screen.getByTestId(testId)).getByTestId(actionTestId),
        ).toHaveTextContent(label),
      );
      const banner = screen.getByTestId(testId);
      expect(banner).not.toHaveTextContent(DEPLOYMENT_TEMPLATES);
      const action = within(banner).getByTestId(actionTestId);
      expect(action).not.toHaveAttribute("href");
      return action;
    };

    const list = renderSandboxes(<SandboxesListPage />, { api: api() });
    await screen.findByTestId("sandboxes-create-refusal");
    fireEvent.click(
      await toTemplates(
        "sandboxes-create-refusal",
        "sandboxes-create-refusal-settings",
        "Open sandbox settings",
      ),
    );
    let location = screen.getByTestId("location");
    expect(location.textContent).toBe(SETTINGS_PATH);
    expect(location.getAttribute("data-hash")).toBe("#templates");
    // The same query Settings reads, under the same key.
    expect(list.queryClient.getQueryData(sandboxKeys.settings("ws-a"))).toEqual(
      view,
    );
    list.unmount();

    const drawer = renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: api() },
    );
    fireEvent.click(
      await toTemplates(
        "create-sandbox-drawer",
        "create-refusal-settings",
        "Open sandbox settings",
      ),
    );
    location = screen.getByTestId("location");
    expect(location.textContent).toBe(SETTINGS_PATH);
    expect(location.getAttribute("data-hash")).toBe("#templates");
    expect(
      drawer.queryClient.getQueryData(sandboxKeys.settings("ws-a")),
    ).toEqual(view);
    drawer.unmount();

    renderSandboxes(<SandboxSettingsPage />, { api: api() });
    await screen.findByTestId("sandbox-settings-refusal");
    fireEvent.click(
      await toTemplates(
        "sandbox-settings-refusal",
        "sandbox-settings-refusal-action",
        "Go to Templates",
      ),
    );
    const card = screen.getByTestId("settings-templates");
    expect(card).toHaveAttribute("id", TEMPLATES_CARD_ID);
    await waitFor(() => expect(document.activeElement).toBe(card));
  });

  it("R6-TEMPLATE-SOURCE: while the settings read has not answered, the drawer does not link to Settings", async () => {
    const caps = refused("template");
    const held = deferred();
    const api = () =>
      fakeApi({
        list: vi.fn(async () => ({
          schemaVersion: SCHEMA,
          sandboxes: [],
          caps,
        })),
        settings: vi.fn(() => held.promise),
      });

    const list = renderSandboxes(<SandboxesListPage />, { api: api() });
    const banner = await screen.findByTestId("sandboxes-create-refusal");
    await flush();
    expect(banner).toHaveTextContent(DEPLOYMENT_TEMPLATES);
    expect(
      within(banner).getByTestId("sandboxes-create-refusal-settings"),
    ).toHaveAttribute("href", SELF_HOST_DOCS);
    list.unmount();

    renderSandboxes(
      <CreateSandboxDrawer
        open
        caps={caps}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      { api: api() },
    );
    await flush();
    const drawer = screen.getByTestId("create-sandbox-drawer");
    expect(
      within(drawer).queryByRole("button", { name: "Open sandbox settings" }),
    ).toBeNull();
  });
});
