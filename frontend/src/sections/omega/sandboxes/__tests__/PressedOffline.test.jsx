import React from "react";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createOmegaClient } from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";

import { createSandboxesApi } from "../api/sandboxesApi";
import CreateSandboxDrawer from "../create/CreateSandboxDrawer";
import DetailActions from "../detail/DetailActions";
import FileRowMenu from "../detail/FileRowMenu";
import SnapshotsTab from "../detail/SnapshotsTab";
import { CAPS_V2, renderSandboxes, sandboxView } from "./helpers";

// Without this the drawer asks whatever runs on this machine.
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: undefined, isLoading: false }),
}));

const NO_CONNECTION =
  "Your browser has no connection, so nothing was sent. Try again when it is back.";
const WAITS =
  "Your browser has no connection, and no answer has come yet. The page waits for the connection.";
const sandbox = sandboxView();
const copy = sandboxView({ id: "sbx_00000000000000000000000c" });
const snapshot = {
  id: "snap_0123456789abcdef01234567",
  sandboxId: sandbox.id,
  createdAt: "2026-10-31T12:00:00.000Z",
  kind: "files",
  contentAddress: { artifactId: "art_1", sha256: "a".repeat(64) },
};

/** The page's real client. `net.down` takes the connection away. */
let net;
function realClient() {
  const answer = (path, method) => {
    if (path.endsWith("/snapshots") && method === "GET")
      return { snapshots: [snapshot] };
    if (path.endsWith("/fork")) return { sandbox: copy };
    if (path.includes("/files/")) return { deleted: "a.txt" };
    if (/snap_\w+$/.test(path)) return { deleted: true };
    return { sandbox };
  };
  const { omegaJson, omegaFetch } = createOmegaClient({
    mintAssertion: createAssertionMinter({
      post: async () => {
        if (net.down) throw new Error("Network Error");
        await net.key;
        if (net.noKey) throw new Error("Network Error");
        if (net.tooMany)
          throw Object.assign(new Error("429"), {
            response: { status: 429, data: {} },
          });
        const accessToken = "omega_delegate_test";
        return { data: { tokenType: "Bearer", accessToken, expiresIn: 45 } };
      },
    }),
    fetchImpl: async (url, { method, headers }) => {
      if (method !== "GET")
        net.sent.push({ method, url, key: headers["Idempotency-Key"] });
      const special = await net.onSend?.(method);
      if (special) return special;
      if (net.down) throw new TypeError("Failed to fetch");
      const { pathname } = new URL(url, "http://localhost");
      return new Response(JSON.stringify(answer(pathname, method)), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  return createSandboxesApi({ omegaJson, omegaFetch });
}
const connection = (up) =>
  act(async () => {
    net.down = !up;
    onlineManager.setOnline(up);
  });
const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  net = { down: false, sent: [] };
  vi.useFakeTimers({ shouldAdvanceTime: true });
});
afterEach(() => {
  onlineManager.setOnline(true);
  vi.useRealTimers();
});

const actions = <DetailActions sandbox={sandbox} />;
const click = async (...ids) => {
  for (const id of ids) fireEvent.click(await screen.findByTestId(id));
};

describe("a button that is pressed without a connection", () => {
  it.each([
    ["Delete", actions, ["sandbox-delete"], "sandbox-delete-confirm"],
    ["Hibernate", actions, [], "sandbox-hibernate"],
    ["Fork", actions, [], "sandbox-fork"],
    ["Snapshot", actions, [], "sandbox-quick-snapshot"],
    [
      "Take snapshot",
      <SnapshotsTab key="tab" sandbox={sandbox} />,
      [],
      "snapshot-take",
    ],
    [
      "Restore",
      <SnapshotsTab key="tab" sandbox={sandbox} />,
      ["snapshot-restore"],
      "restore-confirm",
    ],
    [
      "Create",
      <CreateSandboxDrawer
        key="drawer"
        open
        caps={CAPS_V2}
        onClose={() => {}}
        onCreated={() => {}}
      />,
      [],
      "create-submit",
    ],
    [
      "Delete snapshot",
      <SnapshotsTab key="tab" sandbox={sandbox} />,
      ["snapshot-delete"],
      "snapshot-delete-confirm",
    ],
    [
      "Delete file",
      <FileRowMenu
        key="menu"
        sandboxId={sandbox.id}
        entry={{ name: "a.txt" }}
        path="a.txt"
        canEdit
      />,
      ["file-actions", "file-action-delete"],
      "file-delete-confirm",
    ],
  ])(
    "%s says so at once and does nothing later",
    async (_, page, way, last) => {
      renderSandboxes(page, { api: realClient() });
      await click(...way);
      await screen.findByTestId(last);
      await connection(false);
      await click(last);
      expect(await screen.findByText(NO_CONNECTION)).toBeInTheDocument();
      expect(screen.queryByText(/not known|made all the same/)).toBeNull();
      await connection(true);
      await pass(60_000);
      expect(net.sent).toEqual([]);
      // Pressed again, it is done once.
      await waitFor(() => expect(screen.getByTestId(last)).toBeEnabled());
      await click(last);
      await waitFor(() => expect(net.sent).toHaveLength(1));
      await pass(5_000);
      expect(net.sent).toHaveLength(1);
    },
  );

  it("a dead line that the browser has not noticed: nothing is sent either", async () => {
    renderSandboxes(actions, { api: realClient() });
    net.noKey = true;
    await click("sandbox-fork");
    await pass(3_000);
    expect(
      screen.getByText(
        "Your browser couldn't reach Future AGI, so nothing was sent. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    net.noKey = false;
    await pass(60_000);
    expect(net.sent).toEqual([]);
  });

  it("a copy whose answer was lost waits for the connection, with its own key", async () => {
    renderSandboxes(actions, { api: realClient() });
    net.onSend = async () => {
      net.onSend = null;
      net.down = true;
      onlineManager.setOnline(false);
    };
    await click("sandbox-fork");
    await pass(15_000);
    expect(net.sent).toHaveLength(1);
    expect(screen.getByText(WAITS)).toBeInTheDocument();
    await connection(true);
    await pass(1_000);
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(copy.id),
    );
    await waitFor(() => expect(screen.queryByText(WAITS)).toBeNull());
    expect(net.sent).toHaveLength(2);
    expect(net.sent[1].key).toBe(net.sent[0].key);
  });

  it.each([
    // The browser had sent it twice by itself: the key was used before.
    ["sent once", 1, "sandbox-fork"],
    ["whose first answer was lost", 2, "sandbox-fork"],
    ["whose first answer was lost", 2, "sandbox-quick-snapshot"],
  ])(
    "a request %s is not called unsent when only the repeat gets no key (send %i, %s)",
    async (_, refused, button) => {
      renderSandboxes(actions, { api: realClient() });
      net.onSend = async () => {
        if (net.sent.length < refused) throw new TypeError("Failed to fetch");
        net.onSend = null;
        net.noKey = true;
        onlineManager.setOnline(false);
        return new Response(JSON.stringify({ retryable: true }), {
          status: 401,
          headers: { "Content-Type": "application/json" },
        });
      };
      await click(button);
      await pass(8_000);
      expect(net.sent).toHaveLength(refused);
      expect(screen.queryByText(NO_CONNECTION)).toBeNull();
      expect(screen.getByText(WAITS)).toBeInTheDocument();
      net.noKey = false;
      await connection(true);
      await pass(1_000);
      await waitFor(() => expect(net.sent).toHaveLength(refused + 1));
      await waitFor(() => expect(screen.queryByText(WAITS)).toBeNull());
      if (button === "sandbox-fork")
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent(copy.id),
        );
      expect(new Set(net.sent.map(({ key }) => key)).size).toBe(1);
    },
  );

  it("a copy that was sent is asked for again when the repeat's key was refused", async () => {
    renderSandboxes(actions, { api: realClient() });
    net.onSend = async () => {
      net.onSend = null;
      net.tooMany = true;
      return new Response(JSON.stringify({ retryable: true }), {
        status: 401,
        headers: { "Content-Type": "application/json" },
      });
    };
    await click("sandbox-fork");
    await pass(12_000);
    expect(
      screen.getByText(/The copy may have been made all the same/),
    ).toBeInTheDocument();
    net.tooMany = false;
    await waitFor(() =>
      expect(screen.getByTestId("sandbox-fork")).toBeEnabled(),
    );
    await click("sandbox-fork");
    expect(await screen.findByText(/^The copy is there/)).toBeInTheDocument();
    expect(new Set(net.sent.map(({ key }) => key)).size).toBe(1);
  });

  describe("a deletion that is cancelled", () => {
    const deleteAndCancel = async () => {
      renderSandboxes(actions, { api: realClient() });
      await click("sandbox-delete", "sandbox-delete-confirm");
      await pass(500);
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      await pass(100);
    };

    it("is not sent when it still waits, also when the line works again", async () => {
      let giveKey;
      net.key = new Promise((resolve) => {
        giveKey = resolve;
      });
      await deleteAndCancel();
      expect(
        screen.getByText(`${sandbox.name} was not deleted.`),
      ).toBeInTheDocument();
      expect(screen.getByTestId("sandbox-fork")).toBeEnabled();
      giveKey();
      await pass(30_000);
      expect(net.sent).toEqual([]);
    });

    it("says so when it has already gone out", async () => {
      net.onSend = () => new Promise(() => {});
      await deleteAndCancel();
      expect(net.sent.map(({ method }) => method)).toEqual(["DELETE"]);
      expect(
        screen.getByText(
          `The deletion of ${sandbox.name} is already on its way and can't be taken back.`,
        ),
      ).toBeInTheDocument();
    });
  });
});
