import { describe, it, expect } from "vitest";
import { validateValue, validateRow } from "../schemaValidate";

const strict = { strictKeywords: true };
const messages = (issues) => issues.map((i) => i.message);

describe("validateValue strictKeywords", () => {
  it("is off by default, so dataset screens see no new issues", () => {
    const schema = {
      type: "object",
      properties: {
        n: { type: "number", minimum: 1, maximum: 5 },
        s: { type: "string", minLength: 2, maxLength: 3, pattern: "^a" },
        list: { type: "array", maxItems: 1 },
        c: { const: "x" },
        id: { type: "string", not: { const: "else" } },
      },
    };
    const value = { n: 0, s: "zzzz", list: [1, 2], c: "y", id: "else" };
    expect(validateValue(value, schema)).toEqual([]);
    expect(
      validateRow(
        { n: 0 },
        { properties: { n: { type: "number", minimum: 1 } } },
        { columns: [{ name: "n" }] },
      ).issues,
    ).toEqual([]);
  });

  it("checks minimum and maximum", () => {
    const schema = { type: "integer", minimum: 1, maximum: 60 };
    expect(messages(validateValue(0, schema, [], strict))).toEqual([
      "value must be at least 1",
    ]);
    expect(messages(validateValue(61, schema, [], strict))).toEqual([
      "value must be at most 60",
    ]);
    expect(validateValue(30, schema, [], strict)).toEqual([]);
  });

  it("checks minLength, maxLength (by characters) and pattern", () => {
    const schema = { type: "string", minLength: 2, maxLength: 3 };
    expect(messages(validateValue("a", schema, [], strict))).toEqual([
      "value must be at least 2 characters",
    ]);
    expect(messages(validateValue("abcd", schema, [], strict))).toEqual([
      "value must be at most 3 characters",
    ]);
    expect(validateValue("😀😀", schema, [], strict)).toEqual([]);
    expect(
      messages(
        validateValue(
          "Else",
          { type: "string", pattern: "^[a-z]+$" },
          [{ type: "key", key: "id" }],
          strict,
        ),
      ),
    ).toEqual(["id has an invalid format"]);
  });

  it("never throws on a bad server pattern", () => {
    expect(() =>
      validateValue("x", { type: "string", pattern: "([" }, [], strict),
    ).not.toThrow();
    expect(
      validateValue("x", { type: "string", pattern: "([" }, [], strict),
    ).toEqual([]);
  });

  it("checks maxItems, singular and plural", () => {
    expect(
      messages(validateValue([1, 2], { maxItems: 1 }, [], strict)),
    ).toEqual(["value must have at most 1 item"]);
    expect(
      messages(validateValue([1, 2, 3], { maxItems: 2 }, [], strict)),
    ).toEqual(["value must have at most 2 items"]);
  });

  it("checks const and not const", () => {
    expect(messages(validateValue("y", { const: "x" }, [], strict))).toEqual([
      "value must be x",
    ]);
    expect(
      messages(validateValue({ a: 1 }, { const: { a: 2 } }, [], strict)),
    ).toEqual(['value must be {"a":2}']);
    expect(
      messages(validateValue("else", { not: { const: "else" } }, [], strict)),
    ).toEqual(["value must not be else"]);
    expect(validateValue("if", { not: { const: "else" } }, [], strict)).toEqual(
      [],
    );
  });

  it("threads the option through nested objects and arrays with FA paths", () => {
    const schema = {
      type: "object",
      properties: {
        branches: {
          type: "array",
          maxItems: 10,
          items: {
            type: "object",
            properties: { label: { type: "string", maxLength: 3 } },
          },
        },
      },
    };
    const issues = validateValue(
      { branches: [{ label: "ok" }, { label: "toolong" }] },
      schema,
      [],
      strict,
    );
    expect(issues).toEqual([
      {
        path: "branches[1].label",
        message: "branches[1].label must be at most 3 characters",
      },
    ]);
  });
});
