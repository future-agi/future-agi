import { describe, expect, it } from "vitest";

import { removalResult } from "../signin-result";
import {
  connected,
  disconnectUrl,
  revoked,
} from "../__fixtures__/my-connections";

// A removal has one outcome: whether agents can still use the app, with a
// separate note for an unconfirmed vendor revocation. While an account is
// left with its cleanup pending, the outcome is instead that the disconnect
// is not finished, in the words that account's row in "Your accounts" says.
const APP = "slate-mail";
const NAME = "Slate Mail";
const SAID = `Disconnected. Agents can no longer use ${NAME}.`;
const gatewayUnconfirmed = (appName) =>
  `Disconnected in Future AGI. Agents may still have access to ${appName} until the gateway syncs.`;
const UNFINISHED = (why) =>
  `Your account on ${NAME} is not fully disconnected yet: ${why}. Use Retry disconnect to finish it; you can connect again once it is done.`;
const STILL = `Your account on ${NAME} is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect, then you can connect again.`;
const removed = (extra = {}) => ({
  app: APP,
  removed_servers: [APP],
  removed_virtual_servers: [APP],
  revoked_credentials: [],
  version: 2,
  gateway_synced: true,
  ...extra,
});
// The reader's account on the removed server, as "Your accounts" reads it
// right after the removal: revoked here, its cleanup not confirmed.
const cleanupPending = (serverId = APP, extra = {}) =>
  revoked(serverId, {
    cleanup_pending: true,
    upstream_revocation: "pending",
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
    disconnect_url: disconnectUrl(serverId),
    ...extra,
  });
// The same account once nothing is left to do, the vendor's removal
// confirmed: it leaves "Your accounts".
const finished = (serverId = APP, extra = {}) =>
  revoked(serverId, {
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
    ...extra,
  });

describe("a key app's removal", () => {
  it("stays one clean success when the gateway confirmed it", () => {
    expect(removalResult(removed(), "Acme Docs")).toMatchObject({
      message: "Disconnected. Agents can no longer use Acme Docs.",
      variant: "success",
      pending: false,
      retry: [],
    });
  });
});

describe("a sign-in app's removal", () => {
  it("is a success when every account on it is finished", () => {
    const said = removalResult(removed(), NAME, {
      signIn: true,
      accounts: [finished(), connected("tickets")],
    });
    expect(said).toMatchObject({
      message: SAID,
      variant: "success",
      pending: false,
    });
  });

  it("names the vendor once, with what to do, when an account on it is left to clean up", () => {
    const row = cleanupPending();
    const said = removalResult(removed(), NAME, {
      signIn: true,
      accounts: [row, connected("tickets")],
    });
    expect(said.variant).toBe("warning");
    expect(said.pending).toBe(true);
    expect(said.message).toBe(
      UNFINISHED(`${NAME} has not confirmed that it removed access yet`),
    );
    expect(said.message).not.toMatch(/cleanup|pending/i);
    // The gateway's cleanup of exactly that account can be asked again.
    expect(said.retry).toEqual([row]);
  });

  it("finds the account by the server the removal names", () => {
    const row = cleanupPending("slate-mail-2");
    const said = removalResult(
      removed({ removed_servers: ["slate-mail-2"] }),
      NAME,
      { signIn: true, accounts: [row] },
    );
    expect(said.variant).toBe("warning");
    expect(said.retry).toEqual([row]);
  });

  it("ignores another app's account whose cleanup is pending", () => {
    const said = removalResult(removed(), NAME, {
      signIn: true,
      accounts: [cleanupPending("tickets")],
    });
    expect(said).toMatchObject({ variant: "success", pending: false });
  });

  it("names the gateway, not the vendor, when only the gateway's cleanup is left on the account", () => {
    const row = cleanupPending(APP, { upstream_revocation: "confirmed" });
    const said = removalResult(removed(), NAME, {
      signIn: true,
      accounts: [row],
    });
    expect(said.message).toBe(STILL);
    expect(said.retry).toEqual([row]);
  });

  it("names the account left with its gateway cleanup pending, not another whose vendor alone has not confirmed", () => {
    const gateway = cleanupPending(APP, { upstream_revocation: null });
    const vendor = finished("slate-mail-2", { upstream_revocation: "pending" });
    const said = removalResult(
      removed({ removed_servers: [APP, "slate-mail-2"] }),
      NAME,
      { signIn: true, accounts: [gateway, vendor] },
    );
    expect(said.message).toBe(STILL);
    expect(said.message).not.toContain(`${NAME} has not confirmed`);
    expect(said.retry).toEqual([gateway]);
  });

  it("says the vendor never confirmed, and where to remove access, with nothing to retry", () => {
    const said = removalResult(removed(), NAME, {
      signIn: true,
      accounts: [finished(APP, { upstream_revocation: "unconfirmed" })],
    });
    expect(said.message).toBe(
      `${SAID} ${NAME} did not confirm it removed access; you can remove Future AGI's access in your ${NAME} account settings.`,
    );
    expect(said.retry).toEqual([]);
  });

  it("says in its own words, naming the app, that the gateway has not confirmed the change", () => {
    const said = removalResult(
      removed({
        gateway_synced: false,
        gateway_warning: `${NAME} is disconnected. The gateway has not confirmed it revoked the stored key yet; it stops using it at its next config sync.`,
      }),
      NAME,
      { signIn: true },
    );
    expect(said).toMatchObject({
      message: gatewayUnconfirmed(NAME),
      variant: "info",
      pending: false,
    });
  });

  it("keeps the gateway warning and the separate vendor note when neither has confirmed", () => {
    const said = removalResult(removed({ gateway_synced: false }), NAME, {
      accounts: [finished(APP, { upstream_revocation: "unconfirmed" })],
    });
    expect(said).toMatchObject({
      message: `${gatewayUnconfirmed(NAME)} ${NAME} did not confirm it removed access; you can remove Future AGI's access in your ${NAME} account settings.`,
      variant: "info",
      pending: false,
      unfinished: false,
    });
  });
});

describe("a key app the gateway has not confirmed", () => {
  it("does not claim that agents lost access", () => {
    const said = removalResult(removed({ gateway_synced: false }), "Acme Docs");
    expect(said).toMatchObject({
      variant: "info",
      pending: false,
      message: gatewayUnconfirmed("Acme Docs"),
    });
  });
});

it("does not infer that agents lost access from a removal receipt missing sync", () => {
  expect(
    removalResult(removed({ gateway_synced: undefined }), NAME, {
      requireGatewayConfirmation: true,
    }).message,
  ).toBe(gatewayUnconfirmed(NAME));
});
