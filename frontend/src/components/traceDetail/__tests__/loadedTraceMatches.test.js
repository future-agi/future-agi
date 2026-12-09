import { describe, expect, it } from "vitest";
import { useRef, useState } from "react";
import { act, renderHook } from "@testing-library/react";
import {
  loadedTraceMatches,
  useLoadedTraceFind,
  useRevealFindSpan,
} from "../useLoadedTraceFind";

describe("loadedTraceMatches", () => {
  it.each(["needle", "needle needle"])(
    "explicit navigation restores selection and visibility for %s",
    (output) => {
      const spans = [{ id: "root", children: [{ id: "child", output }] }];
      const { result } = renderHook(() => {
        const containerRef = useRef(null);
        const [selected, setSelected] = useState("root");
        const [expanded, setExpanded] = useState(new Set());
        const [treeQuery, setTreeQuery] = useState("");
        const find = useLoadedTraceFind({
          spans,
          traceId: "trace",
          enabled: true,
          containerRef,
          onSelectSpan: setSelected,
        });
        useRevealFindSpan(
          spans,
          find.match?.spanId,
          setExpanded,
          setTreeQuery,
          find.match,
        );
        return {
          find,
          selected,
          setSelected,
          expanded,
          setExpanded,
          treeQuery,
          setTreeQuery,
        };
      });
      act(() => {
        result.current.find.show();
        result.current.find.setQuery("needle");
      });
      for (const direction of ["next", "prev"]) {
        act(() => {
          result.current.setSelected("root");
          result.current.setExpanded(new Set());
          result.current.setTreeQuery("excluded");
        });
        act(() => result.current.find[direction]());
        expect(result.current.selected).toBe("child");
        expect(result.current.expanded.has("root")).toBe(true);
        expect(result.current.treeQuery).toBe("");
      }
    },
  );
  it("counts nonoverlapping literal occurrences, including attribute keys and primitive values", () => {
    const spans = [
      {
        observation_span: {
          id: "a",
          name: "aaaa",
          input: "AA",
          output: false,
          span_attributes: { aa: ["Aa", 42] },
        },
      },
    ];
    expect(
      loadedTraceMatches(spans, " aa ").map(({ field, occurrence }) => [
        field,
        occurrence,
      ]),
    ).toEqual([
      ["Name", 0],
      ["Name", 1],
      ["Input", 0],
      ["Attributes", 0],
      ["Attributes", 1],
    ]);
    expect(loadedTraceMatches(spans, "false")).toHaveLength(1);
    expect(loadedTraceMatches(spans, "42")).toHaveLength(1);
    expect(loadedTraceMatches(spans, ".*")).toHaveLength(0);
  });

  it("handles unloaded, empty and duplicate spans without counting one span twice", () => {
    const child = { observation_span: { id: "child", output: "find" } };
    const root = { observation_span: { id: "root" }, children: [child] };
    expect(loadedTraceMatches(undefined, "find")).toEqual([]);
    expect(loadedTraceMatches([root], "   ")).toEqual([]);
    expect(loadedTraceMatches([root, child], "FIND")).toHaveLength(1);
  });
});
