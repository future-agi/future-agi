import { describe, it, expect } from "vitest";
import {
  walkPaths,
  expandPaths,
  resolvePath,
  unavailableSideForPath,
  sortSpansForMapping,
} from "./rowPathWalker";

const sessionDetail = {
  name: "sess",
  _internal: "skip-me",
  traces: [
    {
      input: "hi",
      spans: [
        {
          name: "root",
          span_attributes: {
            llm: {
              model_name: "gpt",
              output_messages: [{ message: { content: "deep" } }],
            },
          },
        },
      ],
    },
  ],
};

describe("walkPaths", () => {
  it("emits collection-aware depth-5 paths (array indices ride free)", () => {
    const { paths } = walkPaths(sessionDetail);
    expect(paths).toContain("name"); // depth 1
    expect(paths).toContain("traces.0.input"); // traces(1).input(2)
    expect(paths).toContain("traces.0.spans.0.name"); // traces(1).spans(2).name(3)
    // soft-flattened: span_attributes stripped, llm(3).model_name(4)
    expect(paths).toContain("traces.0.spans.0.llm.model_name");
    // traces(1).spans(2).llm(3).output_messages(4).message(5)
    expect(paths).toContain("traces.0.spans.0.llm.output_messages.0.message");
  });

  it("surfaces span attributes nested to at least five levels eagerly", () => {
    const spanDetail = {
      span_attributes: {
        level1: {
          level2: {
            level3: {
              level4: {
                level5: "leaf",
                nested_obj: { level6: "deeper" },
              },
            },
          },
        },
      },
    };
    const { paths, truncated } = walkPaths(spanDetail);
    expect(paths).toContain("level1.level2.level3.level4.level5");
    expect(paths).toContain("level1.level2.level3.level4.nested_obj");
    expect(paths).not.toContain(
      "level1.level2.level3.level4.nested_obj.level6",
    );
    expect(truncated.has("level1.level2.level3.level4.nested_obj")).toBe(true);
    expect(resolvePath(spanDetail, "level1.level2.level3.level4.level5")).toEqual({
      status: "resolved",
      value: "leaf",
    });
  });

  it("truncates below maxDepth and records the boundary node", () => {
    const { paths, truncated } = walkPaths(sessionDetail);
    // traces(1).spans(2).llm(3).output_messages(4).message(5) is at the
    // eager depth boundary -> its object children need level 6
    expect(paths).toContain("traces.0.spans.0.llm.output_messages.0.message");
    expect(paths).not.toContain(
      "traces.0.spans.0.llm.output_messages.0.message.content",
    );
    expect(
      truncated.has("traces.0.spans.0.llm.output_messages.0.message"),
    ).toBe(true);
  });

  it("skips underscore keys and NO_RECURSE_KEYS children", () => {
    const { paths } = walkPaths({
      _spansLoaded: false,
      raw_log: { huge: { nested: 1 } },
    });
    expect(paths).toContain("raw_log");
    expect(paths).not.toContain("raw_log.huge");
    expect(paths.some((p) => p.startsWith("_"))).toBe(false);
  });

  it("dedupes soft-flattened collisions with top-level winning", () => {
    const { paths } = walkPaths({
      input: "top",
      span_attributes: { input: { value: "attr" } },
    });
    expect(paths.filter((p) => p === "input")).toHaveLength(1);
    expect(paths).toContain("input.value"); // stripped from span_attributes.input.value
  });

  it("returns empty result for null root", () => {
    const { paths, truncated } = walkPaths(null);
    expect(paths).toEqual([]);
    expect(truncated.size).toBe(0);
  });
});

describe("expandPaths", () => {
  const detail = {
    traces: [
      {
        spans: [
          {
            llm: {
              output_messages: [
                { message: { content: { text: "deep", meta: { a: 1 } } } },
              ],
            },
          },
        ],
      },
    ],
  };

  it("walks 5 more named levels below the prefix, absolute paths out", () => {
    const { paths } = expandPaths(
      detail,
      "traces.0.spans.0.llm.output_messages.0",
    );
    // below prefix: message(1).content(2).text(3)
    expect(paths).toContain(
      "traces.0.spans.0.llm.output_messages.0.message.content.text",
    );
    expect(paths).toContain(
      "traces.0.spans.0.llm.output_messages.0.message.content.meta.a",
    );
  });

  it("returns empty for a prefix that resolves to nothing", () => {
    const { paths } = expandPaths(detail, "traces.9.spans");
    expect(paths).toEqual([]);
  });

  it("resolves soft-flattened prefixes (stripped span_attributes)", () => {
    const d = {
      spans: [
        { span_attributes: { llm: { deep: { deeper: { x: { y: 1 } } } } } },
      ],
    };
    // user sees "spans.0.llm.deep" (stripped); expanding it must work
    const { paths } = expandPaths(d, "spans.0.llm.deep");
    expect(paths).toContain("spans.0.llm.deep.deeper.x.y");
  });
});

describe("resolvePath", () => {
  const detail = {
    input: "top-level",
    span_attributes: { llm: { model_name: "gpt" }, input: { value: "attr" } },
    traces: [
      { spans: [{ span_attributes: { cost: 3 } }] },
      { _spansLoaded: false, spans: [] },
    ],
  };

  it("resolves plain and soft-flattened paths", () => {
    expect(resolvePath(detail, "input")).toEqual({
      status: "resolved",
      value: "top-level",
    });
    expect(resolvePath(detail, "llm.model_name")).toEqual({
      status: "resolved",
      value: "gpt",
    });
    expect(resolvePath(detail, "traces.0.spans.0.cost")).toEqual({
      status: "resolved",
      value: 3,
    });
  });

  it("resolves legacy span_attributes-prefixed mappings", () => {
    expect(resolvePath(detail, "span_attributes.llm.model_name")).toEqual({
      status: "resolved",
      value: "gpt",
    });
  });

  it("returns missing for absent paths", () => {
    expect(resolvePath(detail, "nope.nothing").status).toBe("missing");
  });

  it("returns unknown when the walk crosses an unloaded spans collection", () => {
    expect(resolvePath(detail, "traces.1.spans.0.cost").status).toBe("unknown");
  });

  it("returns missing for empty inputs", () => {
    expect(resolvePath(null, "x").status).toBe("missing");
    expect(resolvePath(detail, "").status).toBe("missing");
  });

  it("returns missing without throwing for an object path", () => {
    const path = { value: "input" };
    expect(() => resolvePath(detail, path)).not.toThrow();
    expect(resolvePath(detail, path)).toEqual({ status: "missing" });
  });

  it("returns missing without throwing for an array path", () => {
    const path = ["input", "value"];
    expect(() => resolvePath(detail, path)).not.toThrow();
    expect(resolvePath(detail, path)).toEqual({ status: "missing" });
  });

  it("returns missing without throwing for a number path", () => {
    expect(() => resolvePath(detail, 42)).not.toThrow();
    expect(resolvePath(detail, 42)).toEqual({ status: "missing" });
  });

  it("keeps resolving string paths alongside a non-string one", () => {
    expect(resolvePath(detail, { value: "input" }).status).toBe("missing");
    expect(resolvePath(detail, "input")).toEqual({
      status: "resolved",
      value: "top-level",
    });
    expect(resolvePath(detail, "llm.model_name")).toEqual({
      status: "resolved",
      value: "gpt",
    });
  });
});

describe("dotted attribute keys (flat collector bags)", () => {
  const detail = {
    metadata: {},
    input: null,
    span_attributes: {
      "input.value": "hello",
      "metadata.deep_object": {
        level_01: {
          level_02: {
            level_03: { level_04: { level_05: { leaf: "bottom" } } },
          },
        },
      },
    },
  };

  it("resolvePath walks through an atomic dotted bag key", () => {
    expect(
      resolvePath(
        detail,
        "metadata.deep_object.level_01.level_02.level_03.level_04.level_05.leaf",
      ),
    ).toEqual({ status: "resolved", value: "bottom" });
  });

  it("resolvePath backtracks past a shadowing top-level column", () => {
    expect(resolvePath(detail, "input.value")).toEqual({
      status: "resolved",
      value: "hello",
    });
    expect(
      resolvePath(detail, "metadata.deep_object.level_01.level_02").status,
    ).toBe("resolved");
  });

  it("expandPaths deepens below a truncated dotted-key path", () => {
    const { paths, truncated } = walkPaths(detail);
    expect(paths).toContain(
      "metadata.deep_object.level_01.level_02.level_03.level_04",
    );
    expect(
      truncated.has("metadata.deep_object.level_01.level_02.level_03.level_04"),
    ).toBe(true);
    const expanded = expandPaths(
      detail,
      "metadata.deep_object.level_01.level_02.level_03.level_04",
    );
    expect(expanded.paths).toContain(
      "metadata.deep_object.level_01.level_02.level_03.level_04.level_05.leaf",
    );
    expect(paths).not.toContain(
      "metadata.deep_object.level_01.level_02.level_03.level_04.level_05",
    );
  });
});

describe("sortSpansForMapping", () => {
  it("orders by start_time then id, nulls last — BE resolver parity", () => {
    const spans = [
      { id: "c", start_time: "2026-01-01T00:00:02Z" },
      { id: "b", start_time: null },
      { id: "a", start_time: "2026-01-01T00:00:01Z" },
      { id: "d", start_time: "2026-01-01T00:00:01Z" },
    ];
    expect(sortSpansForMapping(spans).map((s) => s.id)).toEqual([
      "a",
      "d",
      "c",
      "b",
    ]);
  });
});

describe("JSON-stringified span attributes (_resolve_attr parity)", () => {
  const detail = {
    input: "top-level-plain-string",
    span_attributes: {
      "input.value": JSON.stringify({
        prompt: "What is 2+2?",
        nested: { locale: "en" },
      }),
      "output.value": JSON.stringify({ answer: "4" }),
      "retrieval.documents": JSON.stringify([
        { content: "first doc", score: 0.9 },
        { content: "second doc", score: 0.4 },
      ]),
      "bad.json": "{not valid json",
    },
  };

  it("descends into JSON-stringified object and array span attributes", () => {
    expect(resolvePath(detail, "input.value.prompt")).toEqual({
      status: "resolved",
      value: "What is 2+2?",
    });
    expect(resolvePath(detail, "input.value.nested.locale")).toEqual({
      status: "resolved",
      value: "en",
    });
    expect(resolvePath(detail, "output.value.answer")).toEqual({
      status: "resolved",
      value: "4",
    });
    expect(resolvePath(detail, "retrieval.documents.0.content")).toEqual({
      status: "resolved",
      value: "first doc",
    });
    expect(resolvePath(detail, "retrieval.documents.1.score")).toEqual({
      status: "resolved",
      value: 0.4,
    });
  });

  it("preserves raw JSON string on exact leaf match (no premature parse)", () => {
    expect(resolvePath(detail, "output.value")).toEqual({
      status: "resolved",
      value: JSON.stringify({ answer: "4" }),
    });
  });

  it("falls back to `.value` parent when resolving input.prompt -> input.value", () => {
    expect(resolvePath(detail, "input.prompt")).toEqual({
      status: "resolved",
      value: "What is 2+2?",
    });
    expect(resolvePath(detail, "output.answer")).toEqual({
      status: "resolved",
      value: "4",
    });
  });

  it("returns missing for nested object `.value` containers and double-encoded JSON (BE parity)", () => {
    const structured = {
      span_attributes: {
        input: { value: JSON.stringify({ prompt: "nested-prompt" }) },
      },
    };
    expect(resolvePath(structured, "input.prompt")).toEqual({
      status: "missing",
    });
    expect(resolvePath(structured, "input.value.prompt")).toEqual({
      status: "missing",
    });

    const doubleEncoded = {
      span_attributes: {
        "input.value": JSON.stringify({
          prompt: JSON.stringify({ x: 1 }),
        }),
      },
    };
    expect(resolvePath(doubleEncoded, "input.value.prompt.x")).toEqual({
      status: "missing",
    });
  });

  it("reports content_unavailable side through flat JSON-stringified `.value` fallback", () => {
    const unavailable = {
      content_unavailable: ["input"],
      span_attributes: {
        "input.value": JSON.stringify({ prompt: "shortened" }),
      },
    };
    expect(unavailableSideForPath(unavailable, "input.prompt")).toBe("input");
    expect(unavailableSideForPath(unavailable, "input.value.prompt")).toBe(
      "input",
    );
  });

  it("returns missing cleanly on malformed JSON or out-of-range array index", () => {
    expect(resolvePath(detail, "bad.json.key")).toEqual({ status: "missing" });
    expect(resolvePath(detail, "retrieval.documents.9.content")).toEqual({
      status: "missing",
    });
    expect(resolvePath(detail, "input.nonexistent")).toEqual({
      status: "missing",
    });
  });
});
