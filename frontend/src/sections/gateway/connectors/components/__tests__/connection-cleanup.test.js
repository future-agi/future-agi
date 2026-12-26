import { describe, expect, it } from "vitest";

import {
  cleanupNotice,
  disconnectNotice,
  disconnectToast,
  disconnectEndState,
  vendorCleanupWarning,
} from "../connection-cleanup";

// The vendor did not confirm revocation and Future AGI stopped asking. The
// notice names the app, says what happened and where to remove access, and
// shows while gateway eviction may still be pending, when the gateway may
// still hold a cached access token, so it says nothing about who holds the
// tokens.
const UNCONFIRMED =
  "Slate Mail did not confirm that it removed access. You can also remove Future AGI's access in your Slate Mail account settings.";
const NOT_YET =
  "Slate Mail has not confirmed that it removed access yet. Nothing else is needed; Future AGI asks again if you connect again.";
const NO_LONGER = "Agents can no longer use Slate Mail with your account. ";
const GATEWAY_PENDING =
  " Future AGI could not finish removing it yet; use Retry disconnect before you connect again.";
const STILL =
  "Your account on Slate Mail is not fully disconnected yet: agents may still use it until Future AGI finishes removing it; use Retry disconnect, then you can connect again.";
const CUSTODY = /no longer holds|will not retry|old tokens/i;

describe("a vendor revocation that was not confirmed", () => {
  it("says what happened and where to remove access once gateway cleanup is done", () => {
    expect(cleanupNotice("unconfirmed", false, "Slate Mail")).toBe(UNCONFIRMED);
  });

  it("names the vendor when it has no app name", () => {
    expect(cleanupNotice("unconfirmed", false)).toContain(
      "The vendor did not confirm that it removed access.",
    );
  });

  it("claims nothing about who holds the tokens while gateway cleanup is pending", () => {
    const notice = cleanupNotice("unconfirmed", true, "Slate Mail");
    expect(notice).toBe(`${STILL} ${UNCONFIRMED}`);
    expect(notice).not.toMatch(CUSTODY);
  });

  it("says plainly that nothing else is needed while the vendor has not answered yet", () => {
    expect(cleanupNotice("pending", false, "Slate Mail")).toBe(NOT_YET);
  });

  it.each([
    [false, UNCONFIRMED],
    [true, NO_LONGER + UNCONFIRMED + GATEWAY_PENDING],
  ])(
    "after a disconnect the gateway synced, with cleanup pending %s, warns with the same notice",
    (pending, message) => {
      const notice = disconnectNotice(
        "slate-mail",
        {
          disconnected: true,
          gateway_synced: true,
          cleanup_pending: pending,
          upstream_revocation: "unconfirmed",
        },
        "Slate Mail",
      );
      expect(notice).toEqual({ message, variant: "warning" });
      expect(notice.message).not.toMatch(CUSTODY);
    },
  );

  it("names the app, not its slug, when the account is disconnected cleanly", () => {
    expect(
      disconnectNotice(
        "slate-mail",
        { gateway_synced: true, upstream_revocation: "confirmed" },
        "Slate Mail",
      ),
    ).toEqual({
      message: "Your account on Slate Mail is disconnected.",
      variant: "success",
    });
  });
});

describe("a disconnect said in a toast, where no row shows the detail", () => {
  const result = (extra) => ({
    disconnected: true,
    gateway_synced: true,
    cleanup_pending: false,
    upstream_revocation: "confirmed",
    ...extra,
  });

  it.each([
    [
      { upstream_revocation: "pending" },
      "Your account on Slate Mail is disconnected; Slate Mail has not confirmed yet.",
    ],
    [
      { upstream_revocation: "unconfirmed" },
      "Your account on Slate Mail is disconnected; Slate Mail did not confirm it removed access.",
    ],
    [{ gateway_synced: false }, STILL],
    [
      { cleanup_pending: true, upstream_revocation: "pending" },
      "Agents can no longer use Slate Mail with your account, but Future AGI could not finish removing it; use Retry disconnect.",
    ],
    [{}, "Your account on Slate Mail is disconnected."],
  ])("for %o is one short sentence", (extra, message) => {
    const said = disconnectToast("slate-mail", result(extra), "Slate Mail");
    expect(said).toBe(message);
    expect(said.match(/\./g)).toHaveLength(1);
  });

  it("names the vendor generically without an app name", () => {
    expect(
      disconnectToast("slate-mail", result({ upstream_revocation: "pending" })),
    ).toBe(
      "Your account on slate-mail is disconnected; the vendor has not confirmed yet.",
    );
  });
});

it("keeps an unfinished disconnect but withholds retry without a valid scoped target", () => {
  const row = {
    server_id: "slate",
    cleanup_pending: true,
    disconnect_url: "/agentcc/mcp/connect/another/",
  };
  expect(
    disconnectEndState(row, "Slate", {
      requireRetryAuthority: true,
      apiBase: "https://api.example.test",
    }),
  ).toMatchObject({
    unfinished: true,
    action: "Check again",
    text: expect.not.stringMatching(/retry/i),
  });
});

describe("a vendor that does not support revocation", () => {
  it("names the vendor and says access is removed in its account settings", () => {
    const notice = cleanupNotice("revocation_not_supported", false, "Notion");
    expect(notice).toMatch(/Notion/);
    expect(notice).toMatch(/does not support/i);
    expect(notice).not.toBe(cleanupNotice("unconfirmed", false, "Notion"));
  });

  it("keeps the gateway warning while cleanup is pending", () => {
    const notice = cleanupNotice("revocation_not_supported", true, "Notion");
    expect(notice).toMatch(/does not support/i);
    expect(notice).toMatch(/Retry disconnect/);
  });

  it("warns after a disconnect the gateway synced", () => {
    const notice = disconnectNotice(
      "notion",
      {
        disconnected: true,
        gateway_synced: true,
        cleanup_pending: false,
        upstream_revocation: "revocation_not_supported",
      },
      "Notion",
    );
    expect(notice.variant).toBe("warning");
    expect(notice.message).toMatch(/does not support/i);
    expect(
      disconnectToast(
        "notion",
        {
          disconnected: true,
          gateway_synced: true,
          cleanup_pending: false,
          upstream_revocation: "revocation_not_supported",
        },
        "Notion",
      ),
    ).toMatch(/does not support/i);
    expect(vendorCleanupWarning("revocation_not_supported", "Notion")).toMatch(
      /does not support/i,
    );
  });
});
