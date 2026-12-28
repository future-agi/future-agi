import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderSandboxes, settingsView } from "./helpers";
import { session, workspace } from "./session-mock";

// The page's real client. Only the sign-in key and the network are ours: a key
// is for the company and workspace the tab is in when it is asked for.
const tab = vi.hoisted(() => ({
  headers: { "X-Organization-Id": "acme", "X-Workspace-Id": "one" },
  key: null,
}));
vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: tab.headers } },
    post: vi.fn(async () => {
      const place = Object.values(tab.headers).join("-");
      await tab.key;
      return {
        data: {
          tokenType: "Bearer",
          accessToken: `omega_delegate_${place}`,
          expiresIn: 45,
        },
      };
    }),
  },
  endpoints: new Proxy({}, { get: () => new Proxy({}, { get: () => "" }) }),
}));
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
const { createSandboxesApi } = await import("../api/sandboxesApi");

const wait = () => {
  let go;
  const until = new Promise((resolve) => {
    go = resolve;
  });
  return { until, go: () => act(async () => go()) };
};
let sent;
let read;
beforeEach(() => {
  Object.assign(tab.headers, {
    "X-Organization-Id": "acme",
    "X-Workspace-Id": "one",
  });
  tab.key = null;
  sent = [];
  read = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url, { method = "GET", headers }) => {
      const key = new Headers(headers).get("authorization");
      sent.push(`${method} ${key.replace("Bearer omega_delegate_", "")}`);
      if (method === "GET") await read;
      return new Response(
        JSON.stringify(settingsView({ settings: { maxActive: 5 } })),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }),
  );
});
afterEach(() => vi.unstubAllGlobals());

const open = async () => {
  const view = renderSandboxes(<SandboxSettingsPage />, {
    api: createSandboxesApi(),
  });
  await screen.findByTestId("sandbox-settings");
  sent.length = 0;
  fireEvent.change(screen.getByTestId("settings-max-active"), {
    target: { value: "9" },
  });
  return view;
};
const press = () =>
  fireEvent.click(screen.getByTestId("sandbox-settings-save"));

describe("a save that was pressed in one workspace", () => {
  it.each(["X-Workspace-Id", "X-Organization-Id"])(
    "is not sent once the tab is in another one (%s)",
    async (header) => {
      await open();
      const slow = wait();
      read = slow.until;
      press();
      await waitFor(() => expect(sent).toEqual(["GET acme-one"]));
      tab.headers[header] = "other";
      await slow.go();
      expect(
        await screen.findByTestId("sandbox-settings-error"),
      ).toHaveTextContent("You switched to another workspace");
      expect(sent).toEqual(["GET acme-one"]);
    },
  );

  it("is not sent when the switch comes while its key is fetched", async () => {
    await open();
    const slowRead = wait();
    const slowKey = wait();
    read = slowRead.until;
    press();
    await waitFor(() => expect(sent).toHaveLength(1));
    tab.key = slowKey.until;
    await slowRead.go();
    tab.headers["X-Workspace-Id"] = "other";
    await slowKey.go();
    await screen.findByTestId("sandbox-settings-error");
    expect(sent).toEqual(["GET acme-one"]);
  });

  it("is still sent when the page is left inside the app", async () => {
    const { unmount } = await open();
    const slow = wait();
    read = slow.until;
    press();
    await waitFor(() => expect(sent).toHaveLength(1));
    unmount();
    await slow.go();
    await waitFor(() => expect(sent).toEqual(["GET acme-one", "PUT acme-one"]));
  });
});
