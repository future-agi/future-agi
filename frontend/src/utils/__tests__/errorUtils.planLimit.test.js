import { describe, expect, it } from "vitest";
import { getRequestErrorMessage } from "../errorUtils";

describe("getRequestErrorMessage plan-limit handling", () => {
  it("does not append retry guidance to 429 plan-limit or upgrade messages", () => {
    const err = {
      response: {
        status: 429,
        data: {
          message:
            "Row limit reached. Please upgrade to a higher tier to avail more rows.",
        },
      },
    };
    const msg = getRequestErrorMessage(err, "Upload failed");
    expect(msg).toBe(
      "Row limit reached. Please upgrade to a higher tier to avail more rows.",
    );
    expect(msg.toLowerCase()).not.toContain("try again");
  });

  it("still appends retry guidance to generic 429 rate-limit responses", () => {
    const err = {
      response: {
        status: 429,
        data: {
          message: "Too many requests",
        },
      },
    };
    const msg = getRequestErrorMessage(err, "Upload failed");
    expect(msg.toLowerCase()).toContain("try again");
  });
});
