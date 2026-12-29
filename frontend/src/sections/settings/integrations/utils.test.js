import { describe, expect, it } from "vitest";

import {
  CONNECTION_SYNC_POLL_MS,
  connectionSyncPollInterval,
  getErrorMessage,
} from "./utils";

const detailQuery = (status) => ({
  state: { data: { data: { status: true, result: { id: "c1", status } } } },
});

describe("connectionSyncPollInterval", () => {
  it.each(["syncing", "backfilling"])(
    "keeps refetching the detail while the connection is %s",
    (status) => {
      expect(connectionSyncPollInterval(detailQuery(status))).toBe(
        CONNECTION_SYNC_POLL_MS,
      );
    },
  );

  it.each(["active", "error", "paused"])(
    "stops refetching once the connection is %s",
    (status) => {
      expect(connectionSyncPollInterval(detailQuery(status))).toBe(false);
    },
  );

  it("does not poll before the detail has loaded", () => {
    expect(connectionSyncPollInterval({ state: { data: undefined } })).toBe(
      false,
    );
  });
});

describe("getErrorMessage", () => {
  it("returns a human-readable detail from top-level errors", () => {
    expect(
      getErrorMessage(
        { detail: "Webhook URL must start with https://" },
        "Failed to create webhook",
      ),
    ).toBe("Webhook URL must start with https://");
  });

  it("falls back when the extracted message is an object", () => {
    expect(
      getErrorMessage(
        { response: { data: { message: { url: ["Invalid URL"] } } } },
        "Failed to create webhook",
      ),
    ).toBe("Failed to create webhook");
  });
});
