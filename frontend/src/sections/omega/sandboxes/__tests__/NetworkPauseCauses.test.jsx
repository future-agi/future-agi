import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import {
  PAUSE_UNAVAILABLE_TEXT,
  networkOffText,
  pauseErrorText,
} from "../lib/offerCopy";
import { CAPS, fakeApi, renderSandboxes } from "./helpers";
import {
  BANNED_WORDS,
  HELPER_LINE,
  SANDBOX_ID,
  pausable,
  pauseApi,
} from "./pauseFixture";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { display_mode: "oss", features: {} },
    isLoading: false,
    isError: false,
  }),
}));

const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const route = `/dashboard/sandboxes/${SANDBOX_ID}`;

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

// EE's caps when network "full" is left out, one per cause (OME-1392).
const EE_REASONS = {
  workspace_network_disabled:
    'Network "full" is disabled for this workspace: a workspace owner or admin must enable allowNetwork via PUT /workspace/sandboxes/settings before creating network-on sandboxes.',
  operator_network_disabled:
    'Network "full" is disabled by the deployment operator (OMEGA_WORKSPACE_SANDBOX_ALLOW_NETWORK is off).',
  runsc_required:
    "Network on needs the runsc runtime: the sandbox host has runc only.",
};

const offCaps = (code, settings) => ({
  ...CAPS,
  networkModes: ["none"],
  networkUnavailableCode: code,
  networkUnavailableReason: code ? EE_REASONS[code] : null,
  ...(settings ? { settings } : {}),
});

const TEXT = {
  workspace:
    "Network on is turned off for this workspace, so new sandboxes here start with the network off: no network interface besides loopback. A workspace owner or admin can turn it on in Sandbox settings.",
  operator:
    "This deployment doesn't allow sandboxes with the network on, so new sandboxes here start with the network off: no network interface besides loopback. Whoever runs this deployment can allow it.",
  gvisor:
    "Sandboxes with the network on need the gVisor runtime, which this deployment's sandbox host doesn't have, so new sandboxes here start with the network off: no network interface besides loopback.",
  unknown:
    "Sandboxes with the network on can't run on this deployment right now, so new sandboxes here start with the network off: no network interface besides loopback.",
  noCode:
    "This workspace offers sandboxes without a network only. The container has no network interface besides loopback.",
};

function openDrawer(caps) {
  renderSandboxes(
    <CreateSandboxDrawer
      open
      caps={caps}
      onClose={vi.fn()}
      onCreated={vi.fn()}
    />,
    { api: fakeApi() },
  );
}

describe("Create drawer: each network-off cause has its own words", () => {
  it.each([
    ["workspace_network_disabled", TEXT.workspace],
    ["operator_network_disabled", TEXT.operator],
    ["runsc_required", TEXT.gvisor],
    ["egress_firewall_missing", TEXT.unknown],
    [null, TEXT.noCode],
  ])("networkOffText for %s", (code, text) => {
    expect(networkOffText(offCaps(code))).toBe(text);
  });

  it("tells the workspace cause apart from missing gVisor on the same host", () => {
    const workspaceText = networkOffText(offCaps("workspace_network_disabled"));
    const gvisorText = networkOffText(offCaps("runsc_required"));
    expect(workspaceText).not.toBe(gvisorText);
    expect(workspaceText).toMatch(/Sandbox settings/);
    expect(workspaceText).not.toMatch(/gVisor/);
    expect(gvisorText).toMatch(/gVisor/);
    expect(gvisorText).not.toMatch(/Sandbox settings/);
  });

  it("names the workspace setting and links an owner or admin to it", () => {
    openDrawer(offCaps("workspace_network_disabled", { canEdit: true }));
    expect(screen.getByTestId("create-network-toggle")).toBeDisabled();
    expect(screen.getByTestId("create-network-explain").textContent).toBe(
      TEXT.workspace,
    );
    const link = screen.getByTestId("create-network-settings-link");
    expect(link).toHaveTextContent("Open Sandbox settings");
    expect(link).toHaveAttribute("href", "/dashboard/settings/sandboxes");
  });

  it("names the workspace setting without a link for a member", () => {
    openDrawer(offCaps("workspace_network_disabled", { canEdit: false }));
    expect(screen.getByTestId("create-network-explain").textContent).toBe(
      TEXT.workspace,
    );
    expect(screen.queryByTestId("create-network-settings-link")).toBeNull();
  });

  it.each([
    ["operator_network_disabled", TEXT.operator],
    ["runsc_required", TEXT.gvisor],
  ])(
    "shows %s without a settings link and without EE's wording",
    (code, text) => {
      openDrawer(offCaps(code, { canEdit: true }));
      expect(screen.getByTestId("create-network-explain").textContent).toBe(
        text,
      );
      expect(screen.queryByTestId("create-network-settings-link")).toBeNull();
      expect(document.body.textContent).not.toContain(EE_REASONS[code]);
      expect(screen.getByTestId("create-network").textContent).not.toMatch(
        /operator|provider|runsc|OMEGA_|yet\b/i,
      );
    },
  );
});

// EE's sandbox view when the deployment has pause turned off.
const pauseOff = (overrides = {}) =>
  pausable({
    actions: {
      pause: {
        available: false,
        reason:
          "Sandbox pause is disabled on this deployment (OMEGA_WORKSPACE_SANDBOX_PAUSE is off); use hibernate instead.",
      },
    },
    ...overrides,
  });

async function openDetail(view, overrides) {
  const api = pauseApi(view, overrides);
  const rendered = renderSandboxes(<SandboxDetailPage />, { api, route });
  await screen.findByTestId("sandbox-state");
  return { api, ...rendered };
}

describe("Detail: pause turned off on the deployment", () => {
  it("says why Pause is missing and offers Hibernate where Pause would be", async () => {
    await openDetail(pauseOff());
    const note = await screen.findByTestId("sandbox-pause-unavailable");
    expect(note).toHaveTextContent(PAUSE_UNAVAILABLE_TEXT);
    expect(screen.queryByTestId("sandbox-pause")).toBeNull();
    expect(screen.getByTestId("sandbox-hibernate")).toBeEnabled();
    expect(document.body.textContent).not.toContain(
      "OMEGA_WORKSPACE_SANDBOX_PAUSE",
    );
  });

  it("shows Pause for EE's object shape when pause is available", async () => {
    await openDetail(pausable({ actions: { pause: { available: true } } }));
    expect(await screen.findByTestId("sandbox-pause")).toHaveTextContent(
      "Pause",
    );
    expect(screen.getByText(HELPER_LINE)).toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-pause-unavailable")).toBeNull();
  });

  it.each([
    ["actions.pause is false", () => pausable({ actions: { pause: false } })],
    [
      "actions.pause is unavailable without a reason",
      () => pausable({ actions: { pause: { available: false } } }),
    ],
    ["actions is absent", () => pausable({ actions: undefined })],
  ])("says nothing about pause when %s", async (_name, make) => {
    await openDetail(make());
    expect(screen.getByTestId("sandbox-hibernate")).toBeInTheDocument();
    expect(screen.queryByTestId("sandbox-pause")).toBeNull();
    expect(screen.queryByTestId("sandbox-pause-unavailable")).toBeNull();
  });

  it("shows no pause note on a hibernated sandbox", async () => {
    await openDetail(
      pauseOff({ state: "hibernated", hibernatesAt: undefined }),
    );
    expect(screen.queryByTestId("sandbox-pause-unavailable")).toBeNull();
  });
});

describe("Pause: a 409 pause_unavailable", () => {
  const unavailable = () =>
    new OmegaError({
      state: "error",
      status: 409,
      code: "conflict",
      reason: "pause_unavailable",
      message: "x",
      detail: { reason: "pause_unavailable", nextStep: "hibernate" },
    });

  it("names the cause and Hibernate, not a sandbox state", () => {
    expect(pauseErrorText(unavailable())).toBe(PAUSE_UNAVAILABLE_TEXT);
    expect(pauseErrorText(unavailable(), "hibernated")).toBe(
      PAUSE_UNAVAILABLE_TEXT,
    );
    // detail.reason alone is enough.
    expect(
      pauseErrorText(
        new OmegaError({
          state: "error",
          status: 409,
          code: "conflict",
          message: "x",
          detail: { reason: "pause_unavailable" },
        }),
      ),
    ).toBe(PAUSE_UNAVAILABLE_TEXT);
  });

  it("shows the cause after a refused Pause and does not re-read the sandbox", async () => {
    const { api } = await openDetail(pausable(), {
      pause: vi.fn(async () => {
        throw unavailable();
      }),
    });
    const reads = api.get.mock.calls.length;
    fireEvent.click(await screen.findByTestId("sandbox-pause"));
    expect(await screen.findByText(PAUSE_UNAVAILABLE_TEXT)).toBeInTheDocument();
    await waitFor(() => expect(api.pause).toHaveBeenCalledTimes(1));
    expect(api.get.mock.calls.length).toBe(reads);
  });

  it("uses none of the banned words", () => {
    for (const text of [
      PAUSE_UNAVAILABLE_TEXT,
      TEXT.workspace,
      TEXT.operator,
      TEXT.gvisor,
    ]) {
      expect(text).not.toMatch(BANNED_WORDS);
    }
  });
});
