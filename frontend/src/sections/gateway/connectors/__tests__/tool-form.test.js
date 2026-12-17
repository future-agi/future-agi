import { describe, expect, it } from "vitest";

import {
  argumentsJson,
  buildArguments,
  formFields,
  resultText,
  toolAnswer,
  validateToolArguments,
  runFailure,
  startingValues,
  toolDisplayName,
  valuesFromArguments,
} from "../tool-form";

// A tool's arguments as a form built from its input schema: what fields it
// makes, what it sends, and where it stops and leaves the person to JSON.
const SCHEMA = {
  type: "object",
  required: ["query"],
  properties: {
    query: { type: "string", description: "What to look for." },
    limit: { type: "integer", default: 10 },
    ratio: { type: "number" },
    exact: { type: "boolean" },
    sort: { type: "string", enum: ["new", "old"] },
  },
};

describe("toolDisplayName", () => {
  it("prefers the title", () => {
    expect(
      toolDisplayName({ name: "crm__find", title: "Find account" }, "crm"),
    ).toBe("Find account");
  });
  it("strips the server prefix from the name", () => {
    expect(toolDisplayName({ name: "e2e-echo__echo" }, "e2e-echo")).toBe(
      "echo",
    );
  });
  it("keeps a name that is only the prefix, or another server's", () => {
    expect(toolDisplayName({ name: "crm__" }, "crm")).toBe("crm__");
    expect(toolDisplayName({ name: "other__find" }, "crm")).toBe("other__find");
  });
});

describe("formFields", () => {
  it("makes one field per property, in schema order, with its kind", () => {
    const fields = formFields(SCHEMA);
    expect(fields.map((f) => [f.name, f.kind, f.required])).toEqual([
      ["query", "string", true],
      ["limit", "integer", false],
      ["ratio", "number", false],
      ["exact", "boolean", false],
      ["sort", "enum", false],
    ]);
    expect(fields[0].description).toBe("What to look for.");
    expect(fields[4].options).toEqual(["new", "old"]);
  });
  it("has no form for a property of another shape, or no properties", () => {
    expect(
      formFields({
        properties: { a: { type: "string" }, b: { type: "object" } },
      }),
    ).toBeNull();
    expect(formFields({ properties: { a: { type: "array" } } })).toBeNull();
    expect(formFields({ properties: { a: { anyOf: [] } } })).toBeNull();
    expect(formFields({ properties: {} })).toBeNull();
    expect(formFields(null)).toBeNull();
  });
});

describe("buildArguments", () => {
  const fields = formFields(SCHEMA);
  it("sends typed values and leaves out empty optional ones", () => {
    const values = {
      ...startingValues(fields),
      query: " refund ",
      ratio: "0.5",
      sort: "old",
    };
    expect(buildArguments(fields, values)).toEqual({
      args: { query: " refund ", limit: 10, ratio: 0.5, sort: "old" },
      problems: {},
    });
  });
  it("names the problem on each field", () => {
    const values = {
      ...startingValues(fields),
      query: "",
      limit: "2.5",
      ratio: "abc",
    };
    expect(buildArguments(fields, values).problems).toEqual({
      query: "This is required.",
      limit: "Enter a whole number.",
      ratio: "Enter a number.",
    });
  });
  it("sends a boolean only when it is required or differs from its default", () => {
    const values = { ...startingValues(fields), query: "x" };
    expect(buildArguments(fields, values).args).not.toHaveProperty("exact");
    expect(buildArguments(fields, { ...values, exact: true }).args.exact).toBe(
      true,
    );
  });
});

describe("moving between the form and JSON", () => {
  const fields = formFields(SCHEMA);
  it("writes the form's arguments as JSON", () => {
    const values = { ...startingValues(fields), query: "a" };
    expect(JSON.parse(argumentsJson(fields, values))).toEqual({
      query: "a",
      limit: 10,
    });
  });
  it("reads JSON back into the form when the form can show it", () => {
    expect(
      valuesFromArguments(fields, { query: "a", exact: true }),
    ).toMatchObject({
      query: "a",
      exact: true,
      limit: "10",
    });
  });
  it("refuses JSON the form cannot show", () => {
    expect(valuesFromArguments(fields, { query: "a", extra: 1 })).toBeNull();
    expect(valuesFromArguments(fields, { exact: "yes" })).toBeNull();
    expect(valuesFromArguments(fields, [1])).toBeNull();
  });
});

describe("resultText", () => {
  it("joins text parts and lays JSON text out", () => {
    expect(
      resultText({
        content: [
          { type: "text", text: "echo ok" },
          { type: "text", text: '{"a":1}' },
        ],
      }),
    ).toBe('echo ok\n\n{\n  "a": 1\n}');
  });
  it("shows any other part as JSON, and nothing for no content", () => {
    expect(resultText({ content: [{ type: "image", data: "x" }] })).toContain(
      '"type": "image"',
    );
    expect(resultText({})).toBe("");
  });
});

describe("runFailure", () => {
  it("says which tool did not run and why, in a sentence", () => {
    expect(runFailure("upstream timed out", "echo")).toBe(
      "echo did not run. Upstream timed out.",
    );
    expect(runFailure({ message: "Bad key." }, "echo")).toBe(
      "echo did not run. Bad key.",
    );
  });
  it("does not leave the reason blank", () => {
    expect(runFailure(undefined, "echo")).toBe(
      "echo did not run. The gateway gave no reason; try again.",
    );
  });
});

it("validates typed and JSON arguments without echoing parse errors", () => {
  const fields = formFields(SCHEMA);
  expect(
    validateToolArguments(fields, { json: '{"query":"notes","limit":1.5}' })
      .problems,
  ).toEqual({ limit: "Enter a whole number." });
  expect(
    validateToolArguments(fields, { values: { query: "notes", limit: "1.5" } })
      .problems,
  ).toEqual({ limit: "Enter a whole number." });
  expect(validateToolArguments(fields, { json: "not json" }).error).toBe(
    "Fix the JSON and try again.",
  );
});

it("uses one answer for formatted and raw output without copying the gateway envelope", () => {
  const content = [{ type: "text", text: "hello" }];
  expect(
    toolAnswer({
      is_error: false,
      content,
      server_id: "internal",
      guardrail_pre: "internal",
    }),
  ).toEqual({ text: "hello", raw: JSON.stringify(content, null, 2) });
  expect(toolAnswer({ content })).toBeNull();
  expect(
    toolAnswer({ is_error: false, error: "not confirmed", content }),
  ).toBeNull();
});
