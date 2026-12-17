import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { accountLeftList, markSaidAtDisconnect } from "../signin-result";

// The app's own query client keeps unused data for one minute (app.jsx).
// An account the drawer already spoke for at disconnect must stay out of
// "Your accounts" for the rest of the visit, not only for that minute.
const APP_QUERY_DEFAULTS = {
  queries: { staleTime: 5 * 1000, gcTime: 60 * 1000, retry: 1 },
};

const SERVER = "slate-mail";

// The admin's account after a sign-in app's disconnect the vendor did not
// confirm: revoked here, nothing left to retry or start on it.
const unconfirmedAccount = () => ({
  server_id: SERVER,
  status: "revoked",
  connected: false,
  cleanup_pending: false,
  upstream_revocation: "unconfirmed",
  start_url: null,
  disconnect_url: null,
});

let client;

beforeEach(() => {
  vi.useFakeTimers();
  client = new QueryClient({ defaultOptions: APP_QUERY_DEFAULTS });
});

afterEach(() => {
  client.clear();
  vi.useRealTimers();
});

describe("an account disconnected in its app's drawer", () => {
  it("is out of Your accounts right after the disconnect", () => {
    markSaidAtDisconnect(client, [SERVER]);
    expect(accountLeftList(unconfirmedAccount(), client)).toBe(true);
  });

  it("stays out of Your accounts after the app's one-minute cache window has passed", () => {
    markSaidAtDisconnect(client, [SERVER]);
    vi.advanceTimersByTime(61 * 1000);
    expect(accountLeftList(unconfirmedAccount(), client)).toBe(true);
  });

  it("stays out of Your accounts ten minutes later, after more disconnects in between", () => {
    markSaidAtDisconnect(client, [SERVER]);
    vi.advanceTimersByTime(61 * 1000);
    markSaidAtDisconnect(client, ["tickets"]);
    vi.advanceTimersByTime(10 * 60 * 1000);
    expect(accountLeftList(unconfirmedAccount(), client)).toBe(true);
    expect(
      accountLeftList(
        { ...unconfirmedAccount(), server_id: "tickets" },
        client,
      ),
    ).toBe(true);
  });

  it("is listed again in a new visit, which has its own query client", () => {
    markSaidAtDisconnect(client, [SERVER]);
    const nextVisit = new QueryClient({ defaultOptions: APP_QUERY_DEFAULTS });
    expect(accountLeftList(unconfirmedAccount(), nextVisit)).toBe(false);
    nextVisit.clear();
  });

  it("is listed again when there is still something to do on it", () => {
    markSaidAtDisconnect(client, [SERVER]);
    vi.advanceTimersByTime(61 * 1000);
    expect(
      accountLeftList(
        {
          ...unconfirmedAccount(),
          cleanup_pending: true,
          disconnect_url: "/x",
        },
        client,
      ),
    ).toBe(false);
  });
});

it("keeps dismissal scoped to the same organization visit", () => {
  markSaidAtDisconnect(client, [SERVER], { orgId: "org-a" });
  expect(
    accountLeftList(unconfirmedAccount(), client, { orgId: "org-a" }),
  ).toBe(true);
  expect(
    accountLeftList(unconfirmedAccount(), client, { orgId: "org-b" }),
  ).toBe(false);
});

it("keeps a typed cleanup block visible even after the drawer showed its receipt", () => {
  const scope = { orgId: "org-a", viewerId: "viewer-a" };
  markSaidAtDisconnect(client, [SERVER], scope);
  expect(
    accountLeftList(
      {
        ...unconfirmedAccount(),
        start: { state: "unavailable", reason: "cleanup_pending" },
      },
      client,
      scope,
    ),
  ).toBe(false);
  expect(accountLeftList(unconfirmedAccount(), client, scope)).toBe(true);
  expect(
    accountLeftList(unconfirmedAccount(), client, {
      ...scope,
      viewerId: "viewer-b",
    }),
  ).toBe(false);
});
