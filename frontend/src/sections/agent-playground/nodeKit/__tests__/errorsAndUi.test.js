import { describe, it, expect } from "vitest";
import {
  issuePathToFieldName,
  nodeErrorText,
  splitConfigErrors,
} from "../errors";
import {
  actionsOf,
  fieldText,
  fixedFooterOf,
  hasProperties,
  hasUsableItems,
  isInline,
  isVisible,
  itemTitle,
  kindOf,
  optionsOf,
  orderedKeys,
  uiOf,
} from "../schemaUi";

const schema = {
  properties: { branches: {}, timeout_seconds: {}, url: {} },
};

describe("nodeErrorText", () => {
  const rejected = (status, data) => ({ response: { status, data } });

  it("shows a 400 message through the shared safe-message filter", () => {
    expect(nodeErrorText(rejected(400, { result: "url: bad" }))).toBe(
      "url: bad",
    );
    // Several `path: message` pairs fit past the default 240-char cap.
    const long = Array.from({ length: 20 }, (_, i) => `f${i}: required`).join(
      "; ",
    );
    expect(nodeErrorText(rejected(400, { result: long }))).toBe(long);
    // The axios interceptor's rejection: the body plus statusCode.
    expect(nodeErrorText({ result: "url: bad", statusCode: 400 })).toBe(
      "url: bad",
    );
  });

  it("hides server errors and internal detail", () => {
    expect(nodeErrorText(null)).toBe("");
    expect(nodeErrorText(rejected(500, { result: "boom" }))).toBe("");
    expect(
      nodeErrorText(rejected(400, { result: "Traceback (most recent)" })),
    ).toBe("");
  });
});

describe("issuePathToFieldName", () => {
  it("maps FA paths to react-hook-form names", () => {
    expect(issuePathToFieldName("branches[0].conditions[1].left")).toBe(
      "config.branches.0.conditions.1.left",
    );
    expect(issuePathToFieldName("url")).toBe("config.url");
    expect(issuePathToFieldName("value")).toBe("config");
    expect(issuePathToFieldName("")).toBe("config");
    expect(issuePathToFieldName("a", "form")).toBe("form.a");
  });
});

describe("splitConfigErrors", () => {
  it("maps path: message pairs to fields and keeps the rest", () => {
    expect(
      splitConfigErrors(
        "Invalid config. branches[0].label: is required timeout_seconds: must be at most 60",
        schema,
      ),
    ).toEqual({
      fields: [
        { path: "branches[0].label", message: "is required" },
        { path: "timeout_seconds", message: "must be at most 60" },
      ],
      general: ["Invalid config."],
    });
  });

  it("ignores paths that are not config properties", () => {
    expect(splitConfigErrors("Error: something broke", schema)).toEqual({
      fields: [],
      general: ["Error: something broke"],
    });
    expect(splitConfigErrors("", schema)).toEqual({ fields: [], general: [] });
    expect(splitConfigErrors(null, schema).fields).toEqual([]);
    expect(splitConfigErrors("url: ", schema).fields).toEqual([
      { path: "url", message: "is invalid" },
    ]);
  });
});

describe("ui_schema helpers", () => {
  it("orders fields with ui:order and *", () => {
    const props = { a: {}, b: {}, c: {}, d: {} };
    expect(orderedKeys(props, {})).toEqual(["a", "b", "c", "d"]);
    expect(orderedKeys(props, { "ui:order": ["c", "a"] })).toEqual([
      "c",
      "a",
      "b",
      "d",
    ]);
    expect(orderedKeys(props, { "ui:order": ["c", "*", "a", "zz"] })).toEqual([
      "c",
      "b",
      "d",
      "a",
    ]);
    expect(orderedKeys(undefined, {})).toEqual([]);
  });

  it("reads plain-text labels with fallbacks", () => {
    expect(fieldText({ title: "T" }, {}, "k")).toEqual({
      label: "T",
      help: undefined,
      placeholder: undefined,
    });
    expect(
      fieldText(
        { description: "d" },
        { "ui:title": "U", "ui:placeholder": "p", "ui:help": 5 },
        "k",
      ),
    ).toEqual({ label: "U", help: "d", placeholder: "p" });
    expect(fieldText({}, {}, "timeout_seconds").label).toBe("Timeout seconds");
    expect(fieldText({}, {}, "").label).toBe("");
  });

  it("evaluates visibleIf rules", () => {
    const siblings = { operator: "equals" };
    expect(isVisible(undefined, siblings)).toBe(true);
    expect(isVisible({ field: "operator", in: ["equals"] }, siblings)).toBe(
      true,
    );
    expect(isVisible({ field: "operator", notIn: ["equals"] }, siblings)).toBe(
      false,
    );
    expect(isVisible({ field: "operator", equals: "x" }, siblings)).toBe(false);
    expect(isVisible({ field: "operator" }, siblings)).toBe(true);
    expect(isVisible({ field: 1 }, siblings)).toBe(true);
  });

  it("fills item titles from plain values only", () => {
    expect(itemTitle("{label}", { label: "VIP" }, 0, "f")).toBe("VIP");
    expect(itemTitle("Condition {index}", {}, 2, "f")).toBe("Condition 3");
    expect(itemTitle("{obj}", { obj: { a: 1 } }, 0, "f")).toBe("");
    expect(itemTitle(undefined, {}, 0, "f")).toBe("f");
  });

  it("reads footer, options, actions, layout and kinds", () => {
    expect(
      fixedFooterOf({ "ui:fixedFooter": { title: "Else", help: "h" } }),
    ).toEqual({ title: "Else", help: "h" });
    expect(fixedFooterOf({ "ui:fixedFooter": { help: "h" } })).toBeNull();
    expect(fixedFooterOf({})).toBeNull();
    expect(optionsOf({ "ui:options": { a: 1 } })).toEqual({ a: 1 });
    expect(optionsOf({ "ui:options": [] })).toEqual({});
    expect(actionsOf({ "ui:actions": ["a", 1] })).toEqual(["a"]);
    expect(actionsOf({})).toEqual([]);
    expect(isInline({ "ui:layout": "inline" })).toBe(true);
    expect(isInline({})).toBe(false);
    expect(uiOf({ a: { x: 1 }, b: "s" }, "a")).toEqual({ x: 1 });
    expect(uiOf({ b: "s" }, "b")).toEqual({});
    expect(kindOf({ enum: [1] })).toBe("enum");
    expect(kindOf({ type: "integer" })).toBe("integer");
    expect(hasUsableItems({ items: {} })).toBe(true);
    expect(hasUsableItems({ items: [] })).toBe(false);
    expect(hasProperties({ properties: { a: {} } })).toBe(true);
    expect(hasProperties({ properties: {} })).toBe(false);
  });
});
