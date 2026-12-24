import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { OmegaError, OMEGA_STATE } from "src/sections/omega/shared/omegaStates";

import { CAPS_V2, fakeApi, renderSandboxes, settingsView } from "./helpers";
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
const open = async (
  settings,
  operator = { execMaxTimeoutSeconds: 900 },
  rest = {},
) => {
  const stored = { settings, operator };
  const view = settingsView(rest);
  const api = fakeApi({
    settings: vi.fn(async () => ({
      ...view,
      settings: stored.settings,
      operator: { ...view.operator, ...stored.operator },
    })),
  });
  const { queryClient } = renderSandboxes(<SandboxSettingsPage />, { api });
  await screen.findByTestId("sandbox-settings");
  /** The page reads the settings again, as it does when its window is used. */
  api.readAgain = () => act(() => queryClient.invalidateQueries());
  /** What somebody else stores while the page is open. */
  api.store = (next) => Object.assign(stored, next);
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
    expect(await save(api)).toEqual({ ...VIA_API, allowNetwork: true });
  });

  it("leaves the switch for running pages to its own request", async () => {
    // Sent alone it would change only itself, and the cleared limit would stay.
    const api = await open({ previewRunInteractive: true, maxActive: 5 });
    limitRunning("10");
    expect(await save(api)).toEqual({});
  });

  it("lowers a limit on commands to what the operator now allows, and says so", async () => {
    const api = await open(
      { ...VIA_API, maxActive: 5 },
      { execMaxTimeoutSeconds: 60 },
    );
    expect(screen.getByTestId("settings-command-limit")).toHaveTextContent(
      "Commands may run up to 1 min. The 2 min set through the API is more than this deployment allows now; saving this page lowers it.",
    );
    limitRunning("9");
    expect(await save(api)).toEqual({
      ...VIA_API,
      execMaxTimeoutSeconds: 60,
      maxActive: 9,
    });
  });

  it("are taken as they are stored at the save, not as they were when the page was opened", async () => {
    const api = await open({ ...VIA_API, maxActive: 5 });
    // Another admin takes a permission away, and changes two more settings.
    api.store({
      settings: {
        execMaxTimeoutSeconds: 60,
        maxActive: 5,
        idleTtlSeconds: 900,
      },
    });
    limitRunning("9");
    expect(await save(api)).toEqual({
      execMaxTimeoutSeconds: 60,
      idleTtlSeconds: 900,
      maxActive: 9,
    });
  });

  it("saves nothing when the settings can't be read again", async () => {
    const api = await open({ ...VIA_API, maxActive: 5 });
    api.settings.mockRejectedValue(new Error("Omega isn't responding."));
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    expect(
      await screen.findByTestId("sandbox-settings-error"),
    ).toHaveTextContent("Omega isn't responding.");
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it("saves nothing when the change no longer fits what is offered now", async () => {
    const api = await open({ maxActive: 5 });
    api.store({ operator: { maxActivePerWorkspace: 6 } });
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    expect(
      await screen.findByTestId("sandbox-settings-error"),
    ).toHaveTextContent(
      "your change no longer fits them. Running sandboxes limit: A whole number from 1 to 6. Nothing was saved.",
    );
    expect(api.saveSettings).not.toHaveBeenCalled();
  });

  it("names one that the server no longer takes, and can save without it", async () => {
    const api = await open({ ...VIA_API, runtime: "runsc", maxActive: 5 });
    api.saveSettings.mockImplementation(async (body) => {
      if (body.runtime)
        throw new OmegaError({
          state: OMEGA_STATE.ERROR,
          status: 400,
          code: "validation",
          message: "This OCI runtime is not offered on this deployment.",
          detail: { field: "runtime" },
        });
      return {};
    });
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    expect(
      await screen.findByTestId("sandbox-settings-error"),
    ).toHaveTextContent(
      "This OCI runtime is not offered on this deployment. The container runtime was set through the API, not on this page. Without it, this deployment's own setting applies.",
    );
    fireEvent.click(screen.getByTestId("sandbox-settings-save-without"));
    await waitFor(() => expect(api.saveSettings).toHaveBeenCalledTimes(2));
    expect(api.saveSettings.mock.calls[1][0]).toEqual({
      ...VIA_API,
      maxActive: 9,
    });
  });

  it("can't be saved without it while a field has to be put right first", async () => {
    const api = await open({ runtime: "runsc", maxActive: 5 });
    api.saveSettings.mockRejectedValue(
      new OmegaError({
        state: OMEGA_STATE.ERROR,
        status: 400,
        message: "This OCI runtime is not offered on this deployment.",
        detail: { field: "runtime" },
      }),
    );
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    const without = await screen.findByTestId("sandbox-settings-save-without");
    await waitFor(() => expect(without).toBeEnabled());
    // Nobody else changed anything, so the page must not say so.
    limitRunning("0");
    expect(without).toBeDisabled();
    expect(screen.getByTestId("sandbox-settings-save")).toBeDisabled();
    limitRunning("8");
    expect(without).toBeEnabled();
  });

  it("forgets such a refusal when the changes are reset", async () => {
    const api = await open({ runtime: "runsc", maxActive: 5 });
    api.saveSettings.mockRejectedValue(
      new OmegaError({
        state: OMEGA_STATE.ERROR,
        status: 400,
        message: "This OCI runtime is not offered on this deployment.",
        detail: { field: "runtime" },
      }),
    );
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    await screen.findByTestId("sandbox-settings-save-without");
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(screen.queryByTestId("sandbox-settings-save-without")).toBeNull();
  });

  it("offers no such way when the server refuses something that the page shows", async () => {
    const api = await open({ ...VIA_API, maxActive: 5 });
    api.saveSettings.mockRejectedValue(
      new OmegaError({
        state: OMEGA_STATE.ERROR,
        status: 400,
        code: "validation",
        message: "maxActive is too high.",
        detail: { field: "maxActive" },
      }),
    );
    limitRunning("9");
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    await screen.findByText("maxActive is too high.");
    expect(screen.queryByTestId("sandbox-settings-save-without")).toBeNull();
  });

  it("shows the limit on commands, and only when there is one", async () => {
    await open(VIA_API);
    expect(screen.getByTestId("settings-command-limit")).toHaveTextContent(
      "Commands may run up to 2 min.",
    );
    // Nothing was changed yet, so there is nothing to save.
    expect(screen.getByTestId("sandbox-settings-save")).toBeDisabled();
  });

  it("says nothing about saving to somebody who can't", async () => {
    await open(VIA_API, undefined, { canEdit: false });
    expect(screen.getByTestId("settings-command-limit")).toHaveTextContent(
      /^Commands may run up to 2 min\. This was set through the API\.$/,
    );
  });

  it("shows no such line without one", async () => {
    await open({});
    expect(screen.queryByTestId("settings-command-limit")).toBeNull();
  });
});

describe("what somebody else changed while the page was open", () => {
  const notSaved = async (api) => {
    fireEvent.click(screen.getByTestId("sandbox-settings-save"));
    const said = await screen.findByTestId("sandbox-settings-error");
    expect(api.saveSettings).not.toHaveBeenCalled();
    return said;
  };

  it("stays taken away from the same list", async () => {
    const api = await open({});
    api.store({
      settings: {
        sizes: ["small", "medium"],
        templates: ["base", "python-data"],
      },
    });
    fireEvent.click(screen.getByTestId("settings-size-medium"));
    fireEvent.click(screen.getByTestId("settings-template-python-data"));
    expect(await save(api)).toMatchObject({
      sizes: ["small"],
      templates: ["base"],
    });
  });

  it("isn't undone by a list that was changed and changed back", async () => {
    const images = ["alpine:3.20", "debian:12"];
    const api = await open({}, { images });
    fireEvent.click(screen.getByTestId("settings-image-alpine:3.20"));
    fireEvent.click(screen.getByTestId("settings-image-alpine:3.20"));
    api.store({ settings: { images: ["debian:12"] } });
    limitRunning("9");
    expect(await save(api)).toEqual({ images: ["debian:12"], maxActive: 9 });
  });

  it("doesn't swap a default picked here for another without a word", async () => {
    const api = await open({});
    fireEvent.change(screen.getByTestId("settings-default-template"), {
      target: { value: "python-data" },
    });
    api.store({ settings: { templates: ["base", "browser"] } });
    expect(await notSaved(api)).toHaveTextContent(
      "your change no longer fits them. Default template: The default must be one of the templates offered. Nothing was saved.",
    );
  });

  it("is named when it has to be put right first", async () => {
    const api = await open({ maxActive: 8 });
    api.store({ operator: { maxActivePerWorkspace: 6 } });
    fireEvent.click(screen.getByTestId("settings-template-python-data"));
    expect(await notSaved(api)).toHaveTextContent(
      "they have to be put right first. Running sandboxes limit: A whole number from 1 to 6. Nothing was saved.",
    );
  });

  it("is told in the server's words when sandboxes are off now", async () => {
    const api = await open({ maxActive: 5 });
    const now = await api.settings();
    api.settings.mockResolvedValue({
      ...now,
      caps: {
        ...now.caps,
        createRefusal: {
          code: "sandboxes_unavailable",
          reason: "The sandbox host was disconnected.",
        },
      },
    });
    limitRunning("9");
    expect(await notSaved(api)).toHaveTextContent(
      "The sandbox host was disconnected. Nothing was saved.",
    );
  });

  it("appears on the page and leaves the change made here", async () => {
    const api = await open({ maxActive: 5, idleTtlSeconds: 1800 });
    limitRunning("9");
    api.store({ settings: { maxActive: 5, idleTtlSeconds: 900 } });
    await api.readAgain();
    await waitFor(() =>
      expect(screen.getByTestId("settings-idle")).toHaveValue("900"),
    );
    expect(screen.getByTestId("settings-max-active")).toHaveValue(9);
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(screen.getByTestId("settings-max-active")).toHaveValue(5);
    expect(screen.getByTestId("settings-idle")).toHaveValue("900");
  });
});

it("can't be changed while it is saved", async () => {
  const api = await open({ maxActive: 5 });
  let answer;
  api.saveSettings.mockReturnValue(
    new Promise((resolve) => {
      answer = resolve;
    }),
  );
  limitRunning("9");
  await save(api);
  expect(screen.getByTestId("settings-max-active")).toBeDisabled();
  await act(async () => answer({}));
  expect(await screen.findByText("Sandbox settings saved")).toBeInTheDocument();
  expect(screen.getByTestId("settings-max-active")).toBeEnabled();
});

describe("the network switch", () => {
  const toggle = () => screen.getByTestId("settings-allow-network");
  const caps = { ...CAPS_V2, networkModes: ["none"] };

  it("is off until the workspace turns the network on, and turns it on", async () => {
    const api = await open({}, undefined, { caps });
    expect(toggle()).not.toBeChecked();
    fireEvent.click(toggle());
    expect(await save(api)).toEqual({ allowNetwork: true });
  });

  it("stays on when another setting is saved", async () => {
    const api = await open({ allowNetwork: true });
    expect(toggle()).toBeChecked();
    limitRunning("9");
    expect(await save(api)).toEqual({ allowNetwork: true, maxActive: 9 });
  });
});
