import { describe, expect, it } from "vitest";

import { removalResult } from "../signin-result";
import { disconnectEndState } from "../components/connection-cleanup";
import {
  connected,
  disconnectUrl,
  revoked,
  startUrl,
} from "../__fixtures__/my-connections";

// One helper decides a disconnect's end state for the app's drawer and for
// "Your accounts": unfinished, with Retry disconnect, while the account's
// cleanup is pending; settled, Not connected with Connect again, otherwise.
const APP = "slate-mail";
const NAME = "Slate Mail";
const removed = () => ({
  app: APP,
  removed_servers: [APP],
  removed_virtual_servers: [APP],
  revoked_credentials: [],
  version: 2,
  gateway_synced: true,
});
const leftPending = (extra = {}) =>
  revoked(APP, {
    cleanup_pending: true,
    start: { state: "unavailable", reason: "server_not_found" },
    start_url: null,
    disconnect_url: disconnectUrl(APP),
    ...extra,
  });

describe("the end state of a disconnect", () => {
  it("is unfinished, with Retry disconnect as its one action, while the account's cleanup is pending", () => {
    expect(disconnectEndState(leftPending(), NAME)).toEqual({
      unfinished: true,
      label: "Disconnect not finished",
      text: `Your account on ${NAME} is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect, then you can connect again.`,
      action: "Retry disconnect",
    });
  });

  it("names the vendor when its confirmation is the open part", () => {
    expect(
      disconnectEndState(
        leftPending({ upstream_revocation: "unconfirmed" }),
        NAME,
      ).text,
    ).toBe(
      `Your account on ${NAME} is not fully disconnected yet: ${NAME} did not confirm that it removed access. Use Retry disconnect to finish it; you can connect again once it is done. You can also remove Future AGI's access in your ${NAME} account settings.`,
    );
  });

  it("is unfinished when a disconnect's answer said its cleanup is not confirmed, before the row says so", () => {
    expect(
      disconnectEndState(revoked(APP), NAME, { incomplete: true }).unfinished,
    ).toBe(true);
  });

  it("is settled when nothing is pending", () => {
    expect(disconnectEndState(revoked(APP), NAME)).toMatchObject({
      unfinished: false,
      label: "Not connected",
      action: "Connect again",
    });
  });

  it("does not hold a new sign-in the API lets through, when only the vendor has not confirmed", () => {
    const row = leftPending({
      upstream_revocation: "pending",
      start: { state: "ready", reason: "org_oauth_app" },
      start_url: startUrl(APP),
    });
    expect(disconnectEndState(row, NAME).unfinished).toBe(false);
  });
});

describe("a removal whose account is left with its cleanup pending", () => {
  it("says the end state in the words that account's row says", () => {
    const row = leftPending({ upstream_revocation: "pending" });
    const said = removalResult(removed(), NAME, {
      accounts: [row, connected("tickets")],
    });
    const end = disconnectEndState(row, NAME);
    expect(said).toMatchObject({
      message: end.text,
      label: end.label,
      variant: "warning",
      pending: true,
      unfinished: true,
      retry: [row],
    });
  });

  it("is settled once the account's cleanup is confirmed", () => {
    const said = removalResult(removed(), NAME, {
      accounts: [revoked(APP, { start_url: null })],
    });
    expect(said).toMatchObject({
      message: `Disconnected. Agents can no longer use ${NAME}.`,
      label: "Not connected",
      pending: false,
      unfinished: false,
    });
  });
});

it("uses one pending read-only recovery when no authorized retry exists", () => {
  const row = leftPending({ disconnect_url: null });
  const options = { requireRetryAuthority: true };
  const end = disconnectEndState(row, NAME, options);
  const receipt = removalResult(removed(), NAME, {
    accounts: [row],
    ...options,
  });
  expect(end.action).toBe("Check again");
  expect(receipt).toMatchObject({
    message: end.text,
    label: end.label,
    retry: [],
  });
});
