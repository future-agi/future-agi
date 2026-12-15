import { describe, expect, it } from "vitest";
import { validateJsonSchemaText } from "../CreateResponseSchema";

describe("validateJsonSchemaText", () => {
  it("rejects empty input", () => {
    expect(validateJsonSchemaText("")).toBe("JSON schema is required");
    expect(validateJsonSchemaText("   ")).toBe("JSON schema is required");
  });

  it("rejects malformed JSON with a clear error message", () => {
    const err = validateJsonSchemaText('{"type": "object", "properties": {');
    expect(err).toMatch(/^Invalid JSON/);
  });

  it("distinguishes valid JSON that is not a schema object", () => {
    expect(validateJsonSchemaText("[]")).toBe(
      "JSON schema must be a JSON object",
    );
    expect(validateJsonSchemaText('"hello"')).toBe(
      "JSON schema must be a JSON object",
    );
    expect(validateJsonSchemaText("123")).toBe(
      "JSON schema must be a JSON object",
    );
  });

  it("accepts a valid JSON schema object", () => {
    expect(
      validateJsonSchemaText(
        JSON.stringify({
          type: "object",
          properties: { answer: { type: "string" } },
        }),
      ),
    ).toBeNull();
  });
});
