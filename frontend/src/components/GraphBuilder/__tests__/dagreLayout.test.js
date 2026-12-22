import { describe, expect, it } from "vitest";
import { dagreTransformAndLayout } from "../common";

const overlaps = (a, b, width, height) =>
  a.position.x < b.position.x + width &&
  a.position.x + width > b.position.x &&
  a.position.y < b.position.y + height &&
  a.position.y + height > b.position.y;

describe("dagreTransformAndLayout", () => {
  it("converts dagre center coordinates to non-overlapping top-left ReactFlow positions", () => {
    const opts = {
      nodeWidth: 220,
      nodeHeight: 68,
      ranksep: 90,
      nodesep: 60,
      edgesep: 40,
      edgeWidth: 60,
    };
    const rawNodes = [
      { name: "greeting", type: "conversation", isStart: true },
      { name: "verify_identity", type: "conversation" },
      { name: "unexpected_branch", type: "conversation" },
      { name: "resolution", type: "conversation" },
    ];
    const rawEdges = [
      { from: "greeting", to: "verify_identity" },
      { from: "greeting", to: "unexpected_branch" },
      { from: "verify_identity", to: "resolution" },
      { from: "unexpected_branch", to: "resolution" },
    ];

    const { nodes } = dagreTransformAndLayout(
      rawNodes,
      rawEdges,
      {},
      {},
      opts,
    );

    expect(nodes).toHaveLength(4);
    // Top-left coordinates start at or above (0, 0), not shifted by half-size
    expect(Math.min(...nodes.map((n) => n.position.x))).toBeCloseTo(0, 5);
    expect(Math.min(...nodes.map((n) => n.position.y))).toBeCloseTo(0, 5);

    for (let i = 0; i < nodes.length; i += 1) {
      for (let j = i + 1; j < nodes.length; j += 1) {
        expect(
          overlaps(nodes[i], nodes[j], opts.nodeWidth, opts.nodeHeight),
        ).toBe(false);
      }
    }
  });

  it("deduplicates nodes sharing the same name so duplicate nodes never stack on top of each other", () => {
    const rawNodes = [
      { name: "greeting", type: "conversation", isStart: true },
      { name: "greeting", type: "conversation" },
      { name: "closing", type: "conversation" },
    ];
    const rawEdges = [{ from: "greeting", to: "closing" }];

    const { nodes } = dagreTransformAndLayout(
      rawNodes,
      rawEdges,
      {},
      {},
      { nodeWidth: 220, nodeHeight: 68, ranksep: 90, nodesep: 60 },
    );

    expect(nodes.map((n) => n.id)).toEqual(["greeting", "closing"]);
  });
});
