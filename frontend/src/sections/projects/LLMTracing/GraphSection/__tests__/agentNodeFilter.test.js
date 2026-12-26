import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { toggleAgentNodeTypeFilter } from "../agentNodeFilter";

describe("toggleAgentNodeTypeFilter", () => {
  it("adds a node_type filter while preserving existing filters", () => {
    const existing = [
      {
        column_id: "status",
        filter_config: { filter_type: "text", filter_op: "in", filter_value: ["ERROR"] },
      },
    ];
    const next = toggleAgentNodeTypeFilter(existing, { type: "tool" });
    expect(next).toHaveLength(2);
    expect(next[0]).toEqual(existing[0]);
    expect(next[1]).toEqual({
      column_id: "node_type",
      filter_config: {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["tool"],
      },
    });
  });

  it("toggles off when clicking the already-active node_type", () => {
    const active = [
      {
        column_id: "node_type",
        filter_config: { filter_type: "text", filter_op: "in", filter_value: ["tool"] },
      },
    ];
    expect(toggleAgentNodeTypeFilter(active, { type: "tool" })).toEqual([]);
  });

  it("replaces an existing node_type filter with the newly clicked type", () => {
    const active = [
      {
        column_id: "node_type",
        filter_config: { filter_type: "text", filter_op: "in", filter_value: ["llm"] },
      },
    ];
    const next = toggleAgentNodeTypeFilter(active, { type: "tool" });
    expect(next).toEqual([
      {
        column_id: "node_type",
        filter_config: {
          filter_type: "text",
          filter_op: "in",
          filter_value: ["tool"],
        },
      },
    ]);
  });

  it("returns unchanged filters when nodeData has no type", () => {
    const existing = [{ column_id: "status" }];
    expect(toggleAgentNodeTypeFilter(existing, null)).toBe(existing);
    expect(toggleAgentNodeTypeFilter(existing, {})).toBe(existing);
  });
});

describe("LLMTracingView compare AgentPath and CompareAgentGraph wiring", () => {
  it("routes Compare AgentPath and CompareAgentGraph clicks to handleCompareAgentNodeClick", () => {
    const viewPath = path.resolve(__dirname, "../../LLMTracingView.jsx");
    const source = fs.readFileSync(viewPath, "utf8");

    expect(source).toContain("const handleCompareAgentNodeClick = useCallback(");
    expect(source).toMatch(
      /<CompareAgentGraph[\s\S]*?onNodeClick=\{handleCompareAgentNodeClick\}/,
    );
    expect(source).toMatch(
      /<AgentPath[\s\S]*?data=\{compareAgentPathData\}[\s\S]*?onNodeClick=\{handleCompareAgentNodeClick\}/,
    );
    expect(source).toMatch(
      /<AgentPath[\s\S]*?data=\{agentGraphData\}[\s\S]*?onNodeClick=\{handleAgentNodeClick\}/,
    );
  });
});
