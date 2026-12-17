import { describe, expect, it } from "vitest";

import { accountDisconnectResult } from "../signin-result";
import {
  connected,
  disconnectUrl,
  revoked,
} from "../__fixtures__/my-connections";

// Disconnecting one account in an app's drawer has one outcome, as removing
// the app has: the drawer's own words, in green, only when the gateway and
// the vendor both confirmed; otherwise one warning: that the app has not
// confirmed it removed access, or, while Future AGI could not finish, that
// the disconnect is not finished, in the words the account's row in
// "Your accounts" says.
const APP = "slate-mail";
const NAME = "Slate Mail";
const DONE = `Your ${NAME} account is disconnected.`;
const URL = disconnectUrl(APP);
const VENDOR = `${NAME} has not confirmed it removed access`;
const UNFINISHED = "Disconnect not finished";
const answer = (extra = {}) => ({
  disconnected: true,
  gateway_synced: true,
  cleanup_pending: false,
  upstream_revocation: "confirmed",
  ...extra,
});
const said = (result, accounts = []) =>
  accountDisconnectResult(result, NAME, {
    done: DONE,
    serverId: APP,
    url: URL,
    accounts,
  });

describe("an account disconnected from the drawer", () => {
  it("is the drawer's success when the gateway and the vendor confirmed", () => {
    expect(said(answer(), [revoked(APP)])).toMatchObject({
      message: DONE,
      variant: "success",
      pending: false,
      retry: [],
    });
  });

  it("names the vendor while it has not confirmed, with nothing to retry", () => {
    const out = said(answer({ upstream_revocation: "pending" }));
    expect(out.variant).toBe("warning");
    expect(out.pending).toBe(true);
    expect(out.title).toBe(VENDOR);
    expect(out.message).not.toContain("is disconnected");
    expect(out.detail).toContain(
      `${NAME} has not confirmed that it removed access yet.`,
    );
    expect(out.retry).toEqual([]);
  });

  it("names the vendor, and retries at the account's disconnect, while its cleanup is pending too", () => {
    const out = said(
      answer({ cleanup_pending: true, upstream_revocation: "unconfirmed" }),
    );
    expect(out.title).toBe(UNFINISHED);
    expect(out.retry.map((row) => row.disconnect_url)).toEqual([URL]);
  });

  it("names the gateway when the gateway has not confirmed", () => {
    const out = said(answer({ gateway_synced: false }));
    expect(out.variant).toBe("warning");
    expect(out.title).toBe(UNFINISHED);
    expect(out.message.startsWith(`${UNFINISHED}.`)).toBe(true);
    expect(out.retry.map((row) => row.disconnect_url)).toEqual([URL]);
  });

  it("reads the account again: a vendor confirmation still pending there is a warning", () => {
    const row = revoked(APP, { upstream_revocation: "pending" });
    const out = said(answer(), [row, connected("tickets")]);
    expect(out.title).toBe(VENDOR);
    expect(out.retry).toEqual([]);
  });

  it("asks again once for an account the second read also lists as pending", () => {
    const row = revoked(APP, {
      cleanup_pending: true,
      upstream_revocation: null,
      disconnect_url: URL,
    });
    const out = said(answer({ cleanup_pending: true }), [row]);
    expect(out.title).toBe(UNFINISHED);
    expect(out.retry).toHaveLength(1);
  });
});

// An Owner or Admin may disconnect a member's or the organization's account:
// the gateway warning names that account, not "Your account".
describe("someone else's account disconnected from the drawer", () => {
  const LOCALLY =
    "is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect.";
  const MINE = `Your account on ${NAME} is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect, then you can connect again.`;
  const saidFor = (subject) =>
    accountDisconnectResult(answer({ gateway_synced: false }), NAME, {
      done: "done",
      serverId: APP,
      url: URL,
      subject,
    });

  it("names the organization's account", () => {
    const out = saidFor(`The organization's ${NAME} account`);
    expect(out.detail).toBe(`The organization's ${NAME} account ${LOCALLY}`);
    expect(out.message).not.toContain("Your account");
  });

  it("names a member's account by its label", () => {
    const out = saidFor("bo@slate-mail.example.com");
    expect(out.detail).toBe(`bo@slate-mail.example.com ${LOCALLY}`);
  });

  it("keeps the words for the reader's own account", () => {
    expect(saidFor(undefined).detail).toBe(MINE);
    expect(saidFor("Your account").detail).toBe(MINE);
  });
});

it("does not offer a retry against an unbound target in a scoped receipt", () => {
  const result = accountDisconnectResult(
    answer({ gateway_synced: false }),
    NAME,
    {
      done: DONE,
      serverId: APP,
      url: "https://invalid.example.test/read",
      requireRetryAuthority: true,
    },
  );
  expect(result).toMatchObject({ pending: true, retry: [] });
  expect(result.message).not.toContain("Use Retry disconnect");
});
