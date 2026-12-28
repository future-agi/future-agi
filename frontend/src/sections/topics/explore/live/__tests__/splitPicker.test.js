import { describe, expect, it, vi } from "vitest";
import {
  NO_VALUES_REASON,
  RECORDED_KEYS_MAX,
  recordedAttributeKeys,
  splitPickerProperties,
  splitSuggestionOption,
  splitTriggerTip,
  suggestionProperty,
  topicAttributeProperties,
} from "../splitPicker";

describe("an attribute the topics hold no values for", () => {
  // The server's key list, read from every unit of the scope (whole).
  const read = (keys, extra = {}, whole = true) => ({
    data: {
      attributes: keys.map((key) => ({ key, value_type: "string" })),
      attributes_whole: whole,
    },
    isError: false,
    ...extra,
  });
  const userId = { id: "user.id", name: "user.id", category: "attribute" };
  const plan = {
    id: "metadata.plan_tier",
    name: "metadata.plan_tier",
    category: "attribute",
  };

  it("can't split, with 'No values recorded' as the reason", () => {
    const recorded = recordedAttributeKeys(read(["metadata.plan_tier"]));
    const { usable, unavailable } = splitPickerProperties(
      [userId, plan],
      recorded,
    );
    expect(usable.map((p) => p.id)).toContain("metadata.plan_tier");
    expect(usable.map((p) => p.id)).not.toContain("user.id");
    expect(
      unavailable.find(({ property }) => property.id === "user.id").reason,
    ).toBe(NO_VALUES_REASON);
  });

  it("keeps the keys the server never lists, which may hold values", () => {
    const recorded = recordedAttributeKeys(read(["metadata.plan_tier"]));
    const version = {
      id: "prompt_version",
      name: "prompt_version",
      category: "attribute",
    };
    const helpful = {
      id: "annotation.helpful",
      name: "annotation.helpful",
      category: "attribute",
    };
    const { usable } = splitPickerProperties([version, helpful], recorded);
    expect(usable.map((p) => p.id)).toEqual(
      expect.arrayContaining(["prompt_version", "annotation.helpful"]),
    );
  });

  it("is not ruled out while the key list is unread, failed or cut short", () => {
    expect(recordedAttributeKeys(undefined)).toBeNull();
    expect(recordedAttributeKeys({ data: undefined })).toBeNull();
    expect(recordedAttributeKeys(read(["a"], { isError: true }))).toBeNull();
    // An empty list (a cached answer, a filter matching nothing) says nothing.
    expect(recordedAttributeKeys(read([]))).toBeNull();
    const many = Array.from({ length: RECORDED_KEYS_MAX }, (_, i) => `k${i}`);
    expect(recordedAttributeKeys(read(many))).toBeNull();
    // Keys read from the newest units only (a split reads many more), or
    // from a server that doesn't say: a key older units hold may be absent.
    expect(recordedAttributeKeys(read(["a"], {}, false))).toBeNull();
    expect(
      recordedAttributeKeys({
        data: { attributes: [{ key: "a", value_type: "string" }] },
        isError: false,
      }),
    ).toBeNull();
    const { usable } = splitPickerProperties([userId], null);
    expect(usable.map((p) => p.id)).toEqual(
      expect.arrayContaining(["user.id"]),
    );
  });
});

// Split by lists the filter's catalog: what a split can use, and what it
// can't with the reason, plus the server's own split keys.

const CATALOG = [
  { id: "trace_id", name: "Trace ID", category: "system", type: "string" },
  { id: "model", name: "Model", category: "system", type: "string" },
  { id: "latency", name: "Latency", category: "system", type: "number" },
  {
    id: "tone",
    name: "Tone",
    category: "eval",
    type: "string",
    outputType: "PASS_FAIL",
  },
  {
    id: "metadata.plan_tier",
    name: "metadata.plan_tier",
    category: "attribute",
    type: "string",
  },
  { id: "tags", name: "tags", category: "attribute", type: "array" },
];

describe("splitPickerProperties", () => {
  it("lists what a split can use, the server's keys after System", () => {
    const { usable } = splitPickerProperties(CATALOG);
    expect(usable.map((p) => p.id)).toEqual([
      "model",
      "provider",
      "prompt_version",
      "service_version",
      "environment",
      "tool_name",
      "tone",
      "metadata.plan_tier",
    ]);
    expect(usable.find((p) => p.id === "tool_name")).toMatchObject({
      name: "Tool",
      category: "system",
    });
  });

  it("keeps what a split can't use, each with its reason", () => {
    const { unavailable } = splitPickerProperties(CATALOG);
    expect(
      unavailable.map(({ property, reason }) => [property.id, reason]),
    ).toEqual([
      ["trace_id", "Per-session ID: can’t be split"],
      ["latency", "Metric: can’t be split"],
      ["tags", "List: can’t be split"],
    ]);
  });

  it("turns a pick into the split it starts, or none", () => {
    const { toSplit } = splitPickerProperties(CATALOG);
    expect(toSplit(CATALOG[4])).toEqual({
      key: "metadata.plan_tier",
      type: "attribute",
      value_type: "string",
      label: "metadata.plan_tier",
    });
    expect(toSplit(CATALOG[0])).toBeNull();
  });

  it("lists each System field once, and only those topics keep", () => {
    const { usable, unavailable } = splitPickerProperties([
      { id: "model", name: "Model", category: "system", type: "string" },
      // The spans' copy of the same field.
      { id: "model", name: "Model", category: "system", type: "string" },
      {
        id: "user_id_type",
        name: "User ID Type",
        category: "system",
        type: "string",
      },
      {
        id: "user_id_type_2",
        name: "User Id Type",
        category: "system",
        type: "string",
      },
      { id: "trace_name", name: "Trace Name", category: "system" },
      { id: "input", name: "Input", category: "system", type: "string" },
      { id: "user", name: "User", category: "system", type: "string" },
    ]);
    expect(usable.filter((p) => p.id === "model")).toHaveLength(1);
    const reasons = Object.fromEntries(
      unavailable.map(({ property, reason }) => [property.id, reason]),
    );
    expect(reasons).toEqual({
      user_id_type: "Not kept with topics: can’t be split",
      trace_name: "Not kept with topics: can’t be split",
      // A whole message: long text, as the design names it.
      input: "Free text: can’t be split",
      user: "Per-user ID: can’t be split",
    });
  });
});

describe("a server key the catalog names under another key", () => {
  it("is listed once: the server's when the catalog's can't split", () => {
    const { usable, unavailable } = splitPickerProperties([
      {
        id: "environment_name",
        name: "Environment",
        category: "system",
        type: "string",
      },
      { id: "llm.provider", name: "Provider", category: "system" },
    ]);
    const all = [...usable, ...unavailable.map(({ property }) => property)];
    const named = (name) => all.filter((property) => property.name === name);
    expect(named("Environment").map((p) => p.id)).toEqual(["environment"]);
    expect(named("Provider").map((p) => p.id)).toEqual(["provider"]);
    expect(usable.map((p) => p.id)).toEqual([
      "model",
      "provider",
      "prompt_version",
      "service_version",
      "environment",
      "tool_name",
    ]);
  });

  it("is the catalog's when a split can use it", () => {
    const { usable } = splitPickerProperties([
      {
        id: "llm.prompt_template.version",
        name: "Prompt Version",
        category: "system",
        type: "string",
      },
    ]);
    const prompt = usable.filter((p) => p.name === "Prompt Version");
    expect(prompt.map((p) => p.id)).toEqual(["llm.prompt_template.version"]);
  });
});

// A project whose property catalog lists no attributes still lists the ones
// its topics' units hold, under Attributes, typed and splittable.
describe("the topics' own attributes", () => {
  const READ = {
    attributes: [
      { key: "language", value_type: "string", distinct: 4, units: 900 },
      { key: "metadata.plan_tier", value_type: "string", distinct: 3 },
      { key: "turns", value_type: "number", distinct: 12, units: 400 },
      { key: "vip", value_type: "bool", distinct: 2, units: 50 },
    ],
  };

  it("lists the keys the catalog doesn't, as attributes", () => {
    const found = topicAttributeProperties(READ, CATALOG);
    expect(found.map((p) => [p.id, p.category, p.type])).toEqual([
      ["language", "attribute", "string"],
      ["turns", "attribute", "number"],
      ["vip", "attribute", "boolean"],
    ]);
    expect(found.every((p) => p.catalogSearchFallback)).toBe(true);
    expect(topicAttributeProperties(undefined, CATALOG)).toEqual([]);
  });

  it("can split by them", () => {
    const merged = [...CATALOG, ...topicAttributeProperties(READ, CATALOG)];
    const { usable, toSplit } = splitPickerProperties(merged);
    const language = usable.find((p) => p.id === "language");
    expect(toSplit(language)).toEqual({
      key: "language",
      type: "attribute",
      value_type: "string",
      label: "language",
    });
  });
});

describe("a suggested split", () => {
  const item = {
    key: "gen_ai.guardrail.result",
    label: "Result",
    type: "attribute",
    value_type: "string",
    gap_label: "↓11",
    why: "Result = flagged is 11 points lower on Track an order",
    top: false,
  };

  it("reads its raw key on the trigger, a System field by its name", () => {
    expect(suggestionProperty(item)).toEqual({
      key: "gen_ai.guardrail.result",
      type: "attribute",
      value_type: "string",
      label: "gen_ai.guardrail.result",
    });
    expect(
      suggestionProperty({
        key: "prompt_version",
        label: "Prompt version",
        type: "system",
        value_type: "string",
      }),
    ).toMatchObject({ type: "system", label: "Prompt version" });
  });

  it("takes the name the list gives the same key", () => {
    const catalog = [
      {
        id: "prompt_version",
        name: "Prompt Version",
        category: "system",
        type: "string",
      },
    ];
    expect(
      suggestionProperty(
        {
          key: "prompt_version",
          label: "Prompt version",
          type: "system",
          value_type: "string",
        },
        catalog,
      ),
    ).toMatchObject({ key: "prompt_version", label: "Prompt Version" });
  });

  it("shows its gap as a chip, the sentence behind it on hover", () => {
    const onSelect = vi.fn();
    // An attribute the catalog does not list keeps its raw key, as the
    // trigger and the list read it.
    expect(splitSuggestionOption(item, 1, onSelect)).toEqual({
      id: "gen_ai.guardrail.result",
      label: "gen_ai.guardrail.result",
      chip: "↓11",
      chipLabel: "Biggest gap ↓11",
      top: false,
      tip: "Result = flagged is 11 points lower on Track an order",
      onSelect,
    });
    const first = splitSuggestionOption({ ...item, top: true }, 0, onSelect);
    expect(first.top).toBe(true);
    expect(first.tip).toMatch(/^Explains most · /);
  });

  it("names a suggestion as the list names the same property", () => {
    const catalog = [
      { id: "prompt_version", name: "Prompt Version", category: "system" },
    ];
    const option = splitSuggestionOption(
      { key: "prompt_version", label: "Prompt version", type: "system" },
      0,
      vi.fn(),
      catalog,
    );
    expect(option.label).toBe("Prompt Version");
    // A raw key the server title-cases ("Ide") reads raw.
    const raw = splitSuggestionOption(
      { key: "ide", label: "Ide", type: "attribute" },
      1,
      vi.fn(),
    );
    expect(raw.label).toBe("ide");
  });
});

describe("splitTriggerTip", () => {
  it("names the full key, its name and its kind", () => {
    expect(
      splitTriggerTip({
        key: "prompt_version",
        label: "Prompt Version",
        type: "system",
      }),
    ).toBe("prompt_version (Prompt Version) · System");
    expect(
      splitTriggerTip({
        key: "metadata.plan_tier",
        label: "metadata.plan_tier",
        type: "attribute",
      }),
    ).toBe("metadata.plan_tier · Attribute");
  });
});
