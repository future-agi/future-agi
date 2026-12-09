import { describe, it, expect } from "vitest";
import { RUN_STATUS, runStatusOf } from "../runStatus";

describe("refused run status", () => {
  it("is its own neutral outcome, not a danger (failed) role", () => {
    expect(Object.hasOwn(RUN_STATUS, "refused")).toBe(true);
    expect(runStatusOf("refused")).toEqual({
      role: "neutral",
      label: "Refused",
    });
    expect(runStatusOf("REFUSED").role).toBe("neutral");
  });

  it("keeps failed and error as danger", () => {
    expect(runStatusOf("failed").role).toBe("danger");
    expect(runStatusOf("error").role).toBe("danger");
  });
});
