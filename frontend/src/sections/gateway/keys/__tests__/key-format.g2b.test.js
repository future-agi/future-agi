import { describe, expect, it } from "vitest";

import * as keyFormat from "../key-format";

describe("keys/key-format, G2b: no relative age for an event time", () => {
  it("no longer builds an 'exact · relative' last-used string", () => {
    // A key's last use is an event: the pages show it with <EventTime>.
    expect(keyFormat.lastUsedDetail).toBeUndefined();
  });
});
