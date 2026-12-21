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
    input: null,
    output: null,
    span_attributes: {
      "input.value": JSON.stringify({
        prompt: "hello",
        user: { tier: "pro" },
      }),
      "output.value": JSON.stringify({ answer: "42" }),
      "retrieval.documents": JSON.stringify([{ content: "doc-0" }]),
      "plain.value": "not-json",
    },
  };

  it("resolves nested paths inside JSON-stringified input.value, output.value, and retrieval.documents", () => {
    expect(resolvePath(detail, "input.value.prompt")).toEqual({
      status: "resolved",
      value: "hello",
    });
    expect(resolvePath(detail, "input.value.user.tier")).toEqual({
      status: "resolved",
      value: "pro",
    });
    expect(resolvePath(detail, "output.value.answer")).toEqual({
      status: "resolved",
      value: "42",
    });
    expect(resolvePath(detail, "retrieval.documents.0.content")).toEqual({
      status: "resolved",
      value: "doc-0",
    });
  });

  it("resolves shorthand paths via the .value JSON parent fallback matching BE _resolve_attr", () => {
    expect(resolvePath(detail, "input.prompt")).toEqual({
      status: "resolved",
      value: "hello",
    });
    expect(resolvePath(detail, "input.user.tier")).toEqual({
      status: "resolved",
      value: "pro",
    });
    expect(resolvePath(detail, "output.answer")).toEqual({
      status: "resolved",
      value: "42",
    });
  });

  it("returns missing for absent keys or non-JSON string leaves", () => {
    expect(resolvePath(detail, "input.missing")).toEqual({
      status: "missing",
    });
    expect(resolvePath(detail, "plain.nested")).toEqual({
      status: "missing",
    });
  });

  it("does not JSON-parse top-level Trace string fields outside span_attributes", () => {
    const traceRow = {
      input: JSON.stringify({ prompt: "trace-only" }),
      output: JSON.stringify({ answer: "99" }),
    };
    expect(resolvePath(traceRow, "input.prompt")).toEqual({
      status: "missing",
    });
    expect(resolvePath(traceRow, "output.answer")).toEqual({
      status: "missing",
    });
  });

  it("does not re-parse double-stringified JSON inside an already-parsed span attribute", () => {
    const doubleStringified = {
      span_attributes: {
        "input.value": JSON.stringify({
          messages: JSON.stringify([{ role: "user", content: "hi" }]),
        }),
      },
    };
    expect(resolvePath(doubleStringified, "input.messages.0.role")).toEqual({
      status: "missing",
    });
  });

  it("prefers <prefix>.value over <prefix> when both JSON strings exist in span_attributes", () => {
    const bothKeys = {
      span_attributes: {
        "input.value": JSON.stringify({ prompt: "from-value" }),
        input: JSON.stringify({ prompt: "from-plain" }),
      },
    };
    expect(resolvePath(bothKeys, "input.prompt")).toEqual({
      status: "resolved",
      value: "from-value",
    });
  });

  it("preserves content_unavailable side through the .value JSON fallback", () => {
    const unavailableSpan = {
      content_unavailable: ["input"],
      span_attributes: {
        "input.value": JSON.stringify({ prompt: "truncated" }),
      },
    };
    expect(unavailableSideForPath(unavailableSpan, "input.prompt")).toBe(
      "input",
    );
  });

  describe("_walk_dotted_path exact parity across Span, Trace, and Session rows", () => {
    const rowShapes = [
      {
        kind: "Span",
        wrap: (spanAttributes) => ({ span_attributes: spanAttributes }),
        prefix: "",
      },
      {
        kind: "Trace",
        wrap: (spanAttributes) => ({
          spans: [{ span_attributes: spanAttributes }],
        }),
        prefix: "spans.0.",
      },
      {
        kind: "Session",
        wrap: (spanAttributes) => ({
          traces: [{ spans: [{ span_attributes: spanAttributes }] }],
        }),
        prefix: "traces.0.spans.0.",
      },
    ];

    const parityCases = [
      {
        name: "does not join dotted keys inside parsed JSON",
        spanAttributes: {
          "input.value": JSON.stringify({ "user.tier": "gold" }),
        },
        path: "input.user.tier",
        expected: { status: "missing" },
      },
      {
        name: "does not descend into nested span_attributes inside parsed JSON",
        spanAttributes: {
          "input.value": JSON.stringify({
            span_attributes: { q: "nested-bag" },
          }),
        },
        path: "input.q",
        expected: { status: "missing" },
      },
      {
        name: "treats null leaf in .value as a miss and falls through to plain prefix",
        spanAttributes: {
          "input.value": JSON.stringify({ x: null }),
          input: JSON.stringify({ x: "from-plain" }),
        },
        path: "input.x",
        expected: { status: "resolved", value: "from-plain" },
      },
      {
        name: "returns missing when parsed JSON leaf is null with no fallback",
        spanAttributes: {
          "input.value": JSON.stringify({ x: null }),
        },
        path: "input.x",
        expected: { status: "missing" },
      },
      {
        name: "preserves falsy non-null JSON leaves (0, false, empty string)",
        spanAttributes: {
          "input.value": JSON.stringify({ zero: 0, flag: false, empty: "" }),
          input: JSON.stringify({ zero: 99, flag: true, empty: "fallback" }),
        },
        path: "input.zero",
        expected: { status: "resolved", value: 0 },
      },
      {
        name: "preserves false boolean leaf without falling through",
        spanAttributes: {
          "input.value": JSON.stringify({ flag: false }),
          input: JSON.stringify({ flag: true }),
        },
        path: "input.flag",
        expected: { status: "resolved", value: false },
      },
      {
        name: "preserves empty string leaf without falling through",
        spanAttributes: {
          "input.value": JSON.stringify({ empty: "" }),
          input: JSON.stringify({ empty: "fallback" }),
        },
        path: "input.empty",
        expected: { status: "resolved", value: "" },
      },
      {
        name: "ignores prototype properties on parsed JSON objects",
        spanAttributes: {
          "input.value": JSON.stringify({}),
        },
        path: "input.toString",
        expected: { status: "missing" },
      },
      {
        name: "rejects leading UTF-8 BOM JSON strings matching Python strip/json.loads",
        spanAttributes: {
          bom: '\uFEFF{"a":1}',
        },
        path: "bom.a",
        expected: { status: "missing" },
      },
      {
        name: "aborts fallback on single-quoted Python dict in <prefix>.value instead of returning later candidate",
        spanAttributes: {
          "input.value": "{'prompt': 'A'}",
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "missing" },
      },
      {
        name: "aborts fallback on trailing-comma JSON in <prefix>.value instead of returning later candidate",
        spanAttributes: {
          "input.value": '{"prompt": "A",}',
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "missing" },
      },
      {
        name: "aborts fallback on NaN/Infinity JSON in <prefix>.value instead of returning later candidate",
        spanAttributes: {
          "input.value": '{"score": NaN, "prompt": "A"}',
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "missing" },
      },
      {
        name: "aborts fallback on raw newline in JSON string in <prefix>.value instead of returning later candidate",
        spanAttributes: {
          "input.value": '{"prompt": "line1\nline2"}',
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "missing" },
      },
      {
        name: "aborts fallback on comments or unquoted keys in <prefix>.value instead of returning later candidate",
        spanAttributes: {
          "input.value": '{prompt: /* c */ "A"}',
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "missing" },
      },
      {
        name: "trims Python whitespace (\\x1c-\\x1f, \\x85) around JSON in <prefix>.value",
        spanAttributes: {
          "input.value": '\x1c\x1f{"prompt": "A"}\x85',
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "resolved", value: "A" },
      },
      {
        name: "walks already-object <prefix>.value without falling through to later candidate",
        spanAttributes: {
          "input.value": { prompt: "A" },
          input: JSON.stringify({ prompt: "B" }),
        },
        path: "input.prompt",
        expected: { status: "resolved", value: "A" },
      },
      {
        name: "walks already-array <prefix>.value without falling through to later candidate",
        spanAttributes: {
          "input.value": ["A", "B"],
          input: JSON.stringify(["C"]),
        },
        path: "input.0",
        expected: { status: "resolved", value: "A" },
      },
    ];

    rowShapes.forEach(({ kind, wrap, prefix }) => {
      parityCases.forEach(({ name, spanAttributes, path, expected }) => {
        it(`${kind}: ${name}`, () => {
          expect(resolvePath(wrap(spanAttributes), `${prefix}${path}`)).toEqual(
            expected,
          );
        });
      });
    });
  });
});
