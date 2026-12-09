import { describe, expect, it } from "vitest";
import { approvalsRefetchInterval } from "./useApprovals";

// A pending card whose call's record has not reached the console yet asks
// again every 2 seconds, so its arguments appear as soon as they are stored.
const query = (rows) => ({ state: { data: rows } });

describe("approvals refetch interval", () => {
  it("asks every 2 seconds while a call's record is on its way", () => {
    expect(
      approvalsRefetchInterval(
        query([
          { call: { recorded: true, reason: "recorded" } },
          { call: { recorded: false, reason: "awaiting_record" } },
        ]),
      ),
    ).toBe(2000);
  });
  it("asks every 5 seconds otherwise", () => {
    expect(
      approvalsRefetchInterval(
        query([{ call: { recorded: false, reason: "not_recorded" } }, {}]),
      ),
    ).toBe(5000);
    expect(approvalsRefetchInterval(query(undefined))).toBe(5000);
    expect(approvalsRefetchInterval(undefined)).toBe(5000);
  });
});
