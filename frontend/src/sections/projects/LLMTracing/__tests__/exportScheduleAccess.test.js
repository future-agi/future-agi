import { describe, expect, it } from "vitest";
import { requestErrorMessage } from "../exportScheduleAccess";

describe("requestErrorMessage", () => {
  const fallback = "Fallback message";

  it("returns detail for 400 error envelopes", () => {
    expect(
      requestErrorMessage(
        { statusCode: 400, detail: "fields: Unknown export field: x" },
        fallback,
      ),
    ).toBe("fields: Unknown export field: x");
  });

  it("returns detail for 403 refusal envelopes", () => {
    expect(
      requestErrorMessage(
        { statusCode: 403, detail: "Only an Admin can export." },
        fallback,
      ),
    ).toBe("Only an Admin can export.");
  });

  it("returns the fallback for 500, network errors, and 400 without detail", () => {
    expect(
      requestErrorMessage(
        { statusCode: 500, detail: "Internal server error" },
        fallback,
      ),
    ).toBe(fallback);
    expect(
      requestErrorMessage(
        { message: "Network Error", statusCode: undefined },
        fallback,
      ),
    ).toBe(fallback);
    expect(requestErrorMessage({ statusCode: 400 }, fallback)).toBe(fallback);
    expect(requestErrorMessage({ statusCode: 400, detail: "" }, fallback)).toBe(
      fallback,
    );
  });
});
