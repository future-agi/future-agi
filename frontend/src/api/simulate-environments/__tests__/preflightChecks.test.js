import { describe, it, expect } from "vitest";
import { normalizePreflightCheck } from "../preflightChecks";

describe("normalizePreflightCheck", () => {
  it("uses neutral copy for an unclear start with no detail", () => {
    const check = normalizePreflightCheck(
      {
        id: "source.entrypoints",
        status: "block",
        reason_code: "entrypoint_ambiguous",
      },
      0,
    );

    expect(check.detail).toBe(
      "We couldn't tell which way to start your agent.",
    );
  });
});
