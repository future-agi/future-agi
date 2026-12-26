import { describe, it, expect } from "vitest";
import { defaultEnvironmentName } from "../BuildEnvironmentDialog";

describe("defaultEnvironmentName", () => {
  it("appends 'environment' when the agent name does not already end with it", () => {
    expect(defaultEnvironmentName("Ledgerly help desk (Haystack)")).toBe(
      "Ledgerly help desk (Haystack) environment",
    );
  });

  it("does not double the suffix when the name already ends with 'environment'", () => {
    expect(
      defaultEnvironmentName("Ledgerly help desk (Haystack) environment"),
    ).toBe("Ledgerly help desk (Haystack) environment");
    expect(defaultEnvironmentName("Support Environment")).toBe(
      "Support Environment",
    );
    expect(defaultEnvironmentName("billing-environment")).toBe(
      "billing-environment",
    );
    expect(defaultEnvironmentName("billing_environment")).toBe(
      "billing_environment",
    );
    expect(defaultEnvironmentName("Environment")).toBe("Environment");
  });

  it("falls back cleanly for empty or whitespace names", () => {
    expect(defaultEnvironmentName("")).toBe("Environment");
    expect(defaultEnvironmentName("   ")).toBe("Environment");
    expect(defaultEnvironmentName(null)).toBe("Environment");
  });
});
