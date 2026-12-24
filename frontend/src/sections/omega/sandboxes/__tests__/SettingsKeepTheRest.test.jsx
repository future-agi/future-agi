import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { fakeApi, renderSandboxes, settingsView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxSettingsPage } = await import(
  "../settings/SandboxSettingsPage"
);

const VIA_API = {
  execMaxTimeoutSeconds: 120,
  agentEgressHosts: { "agent-billing": ["api.example.com"] },
};
const open = async (settings, operator = { execMaxTimeoutSeconds: 900 }) => {
  const view = settingsView({ settings });
  const api = fakeApi({
    settings: vi.fn(async () => ({
      ...view,
      operator: { ...view.operator, ...operator },
    })),
  });
  renderSandboxes(<SandboxSettingsPage />, { api });
  await screen.findByTestId("sandbox-settings");
  return api;
};
const save = async (api) => {
  fireEvent.click(screen.getByTestId("sandbox-settings-save"));
  await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(1));
  return api.saveSettings.mock.calls[0][0];
};
const limitRunning = (value) =>
  fireEvent.change(screen.getByTestId("settings-max-active"), {
    target: { value },
  });

describe("settings that were made through the API", () => {
  it("are still there after another setting is saved on the page", async () => {
    const api = await open({ ...VIA_API, maxActive: 5 });
    limitRunning("9");
    expect(await save(api)).toEqual({ ...VIA_API, maxActive: 9 });
  });

  it("don't keep a setting that the page itself was asked to clear", async () => {
    const api = await open({ ...VIA_API, maxActive: 5, allowNetwork: false });
    fireEvent.click(screen.getByTestId("settings-allow-network"));
    limitRunning("10");
    expect(await save(api)).toEqual(VIA_API);
  });

  it("leaves the switch for running pages to its own request", async () => {
    // Sent alone it would change only itself, and the cleared limit would stay.
    const api = await open({ previewRunInteractive: true, maxActive: 5 });
    limitRunning("10");
    expect(await save(api)).toEqual({});
  });

  it("drops a limit on commands above what the operator now allows", async () => {
    const api = await open(
      { ...VIA_API, maxActive: 5 },
      { execMaxTimeoutSeconds: 60 },
    );
    expect(screen.queryByTestId("settings-command-limit")).toBeNull();
    limitRunning("9");
    expect(await save(api)).toEqual({
      agentEgressHosts: VIA_API.agentEgressHosts,
      maxActive: 9,
    });
  });

  it("shows the limit on commands, and only when there is one", async () => {
    await open(VIA_API);
    expect(screen.getByTestId("settings-command-limit")).toHaveTextContent(
      "Commands may run up to 2 min.",
    );
    // Nothing was changed yet, so there is nothing to save.
    expect(screen.getByTestId("sandbox-settings-save")).toBeDisabled();
  });

  it("shows no such line without one", async () => {
    await open({});
    expect(screen.queryByTestId("settings-command-limit")).toBeNull();
  });
});
