import { describe, expect, it } from "vitest";
import { buildProviderRows } from "./provider-rows";

describe("provider rows (r5)", () => {
  it("names a preset provider by its label, not its config key", () => {
    const rows = buildProviderRows(
      { providers: { openai: { base_url: "https://api.openai.com" } } },
      null,
      null,
    );
    expect(rows[0].displayName).toBe("OpenAI");
  });
});
