import { describe, it, expect } from "vitest";
import { renderHook } from "@testing-library/react";
import useResolvedExecution, { latestStepId } from "../useResolvedExecution";

const EXEC_ID = "exec-root";

const executionData = {
  nodes: [
    { id: "node-1", nodeExecution: { id: "ne-1" } },
    {
      id: "node-2",
      subGraph: {
        id: "sg-exec-1",
        nodes: [
          { id: "inner-1", nodeExecution: { id: "ne-inner-1" } },
          { id: "inner-2", nodeExecution: { id: "ne-inner-2" } },
        ],
      },
    },
    { id: "node-3" }, // pending — no nodeExecution
  ],
};

describe("useResolvedExecution", () => {
  const run = (selectedNodeId, data = executionData, execId = EXEC_ID) =>
    renderHook(() =>
      useResolvedExecution({
        selectedNodeId,
        executionData: data,
        executionId: execId,
      }),
    ).result.current;

  // -----------------------------------------------------------------------
  // Null / missing inputs
  // -----------------------------------------------------------------------
  it("returns nulls when selectedNodeId is null", () => {
    const { nodeExecutionId, resolvedExecutionId } = run(null);
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  it("returns nulls when executionData is null", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-1", null);
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  it("returns nulls when executionData.nodes is undefined", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-1", {});
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  // -----------------------------------------------------------------------
  // Top-level nodes
  // -----------------------------------------------------------------------
  it("resolves top-level node with execution", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-1");
    expect(nodeExecutionId).toBe("ne-1");
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  it("resolves top-level node_execution snake_case variant", () => {
    const snakeCaseData = {
      nodes: [{ id: "node-snake", node_execution: { id: "ne-snake" } }],
    };
    const { nodeExecutionId, resolvedExecutionId } = run(
      "node-snake",
      snakeCaseData,
    );
    expect(nodeExecutionId).toBe("ne-snake");
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  it("returns null nodeExecutionId for pending top-level node", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-3");
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  it("returns null nodeExecutionId for nonexistent top-level node", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("nonexistent");
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe(EXEC_ID);
  });

  // -----------------------------------------------------------------------
  // Subgraph inner nodes
  // -----------------------------------------------------------------------
  it("resolves first subgraph inner node", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-2__inner-1");
    expect(nodeExecutionId).toBe("ne-inner-1");
    expect(resolvedExecutionId).toBe("sg-exec-1");
  });

  it("resolves second subgraph inner node", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-2__inner-2");
    expect(nodeExecutionId).toBe("ne-inner-2");
    expect(resolvedExecutionId).toBe("sg-exec-1");
  });

  it("returns null nodeExecutionId when inner node not found", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("node-2__nonexistent");
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBe("sg-exec-1");
  });

  it("returns null for both when parent node not found", () => {
    const { nodeExecutionId, resolvedExecutionId } = run("bad-id__inner-1");
    expect(nodeExecutionId).toBeNull();
    expect(resolvedExecutionId).toBeNull();
  });

  // -----------------------------------------------------------------------
  // snake_case variant (sub_graph)
  // -----------------------------------------------------------------------
  it("resolves sub_graph snake_case variant for resolvedExecutionId", () => {
    const snakeCaseData = {
      nodes: [
        {
          id: "node-s",
          sub_graph: {
            id: "sg-snake",
            nodes: [{ id: "s-inner", node_execution: { id: "ne-s-inner" } }],
          },
        },
      ],
    };
    const { nodeExecutionId, resolvedExecutionId } = run(
      "node-s__s-inner",
      snakeCaseData,
    );
    expect(resolvedExecutionId).toBe("sg-snake");
    // sub_graph fallback now handled — inner node is found
    expect(nodeExecutionId).toBe("ne-s-inner");
  });

  // -----------------------------------------------------------------------
  // List rows
  // -----------------------------------------------------------------------
  it("builds list rows for executed nodes with resolvable IDs and durations", () => {
    const at = (time) => (time ? `2026-12-01T${time}Z` : null);
    const exec = (id, start, end) => ({
      id,
      status: "success",
      started_at: at(start),
      completed_at: at(end),
      error_message: null,
    });
    const data = {
      nodes: [
        {
          id: "p",
          type: "subgraph",
          name: "Sub agent",
          node_execution: exec("ne-p", "10:00:00", "10:00:00"),
          sub_graph: {
            id: "sg",
            nodes: [
              {
                id: "i",
                type: "atomic",
                node_template_name: "llm_prompt",
                name: "Inner",
                node_execution: exec("ne-i", "10:00:00"),
                sub_graph: null,
              },
              { id: "skip", type: "atomic", node_execution: null },
            ],
          },
        },
        { id: "pending", type: "atomic", node_execution: null },
      ],
    };
    const { listNodes } = run(null, data);
    const startedAt = Date.parse(at("10:00:00"));
    expect(listNodes).toEqual([
      {
        id: "p",
        name: "Sub agent",
        type: "agent",
        duration: 0,
        startedAt,
        children: [
          {
            id: "p__i",
            name: "Inner",
            type: "llm_prompt",
            startedAt,
            children: [],
          },
        ],
      },
    ]);
    expect(listNodes[0].children[0].duration).toBeUndefined();
    expect(run(listNodes[0].children[0].id, data)).toMatchObject({
      nodeExecutionId: "ne-i",
      resolvedExecutionId: "sg",
    });
  });

  it("lists and resolves executed nodes below the first subgraph level", () => {
    const data = {
      nodes: [
        {
          id: "p",
          type: "subgraph",
          name: "Outer agent",
          node_execution: { id: "ne-p", status: "success" },
          sub_graph: {
            id: "sg",
            nodes: [
              {
                id: "i",
                type: "subgraph",
                name: "Inner agent",
                node_execution: { id: "ne-inner", status: "success" },
                sub_graph: {
                  id: "sg-deep",
                  nodes: [
                    {
                      id: "g",
                      type: "atomic",
                      node_template_name: "code_execution",
                      name: "Grandchild",
                      node_execution: { id: "ne-g", status: "running" },
                    },
                    { id: "pending", type: "atomic", node_execution: null },
                  ],
                },
              },
            ],
          },
        },
      ],
    };
    const { listNodes } = run(null, data);
    const inner = listNodes[0].children[0];
    expect(inner.id).toBe("p__i");
    expect(inner.children).toEqual([
      {
        id: "p__i__g",
        name: "Grandchild",
        type: "code_execution",
        startedAt: 0, // no start reported
        children: [],
      },
    ]);
    expect(run("p__i__g", data)).toMatchObject({
      nodeExecutionId: "ne-g",
      resolvedExecutionId: "sg-deep",
    });
    expect(run("p__i", data)).toMatchObject({
      nodeExecutionId: "ne-inner",
      resolvedExecutionId: "sg",
    });
  });

  it("lists steps in the order they started, not graph order", () => {
    const step = (id, start) => ({
      id,
      type: "atomic",
      node_template_name: id,
      name: id,
      node_execution: {
        id: `ne-${id}`,
        status: "success",
        ...(start && { started_at: `2026-12-01T${start}Z` }),
      },
    });
    const data = {
      nodes: [
        step("http_request", "10:00:05"),
        step("no_start"),
        step("llm_prompt", "10:00:01"),
      ],
    };
    const ids = run(null, data).listNodes.map((row) => row.id);
    expect(ids).toEqual(["llm_prompt", "http_request", "no_start"]);
  });

  it("does not list pending or skipped records as steps", () => {
    const step = (id, status) => ({
      id,
      type: "atomic",
      name: id,
      node_execution: { id: `ne-${id}`, status },
    });
    const data = {
      nodes: [
        step("done", "success"),
        step("waiting", "PENDING"),
        step("skipped", "skipped"),
        step("failed", "failed"),
      ],
    };
    const ids = run(null, data).listNodes.map((row) => row.id);
    expect(ids).toEqual(["done", "failed"]);
  });

  it("picks the latest started step at any depth; a tie goes to the later row", () => {
    const rows = [
      {
        id: "a",
        startedAt: 1,
        children: [{ id: "a__b", startedAt: 5, children: [] }],
      },
      { id: "c", startedAt: 5, children: [] },
      { id: "d", startedAt: 0, children: [] },
    ];
    expect(latestStepId(rows)).toBe("c");
    expect(latestStepId(rows.slice(0, 1))).toBe("a__b");
    expect(latestStepId([])).toBeNull();
  });

  // -----------------------------------------------------------------------
  // Run status of a step two sub-agent levels down (resolvedRunStatus)
  // -----------------------------------------------------------------------
  // The p__i__g fixture above, with a status on each sub-agent's own run:
  // `sg` is p's run and `sg-deep` is p__i's run. The walk reads these
  // sub_graph statuses (useResolvedExecution.js:92-95), not the steps'
  // node_execution, which stay "running" here.
  //
  // Of the four cases below, only (a) fails if the walk checked just the
  // first level: (b), (c) and (d) expect what such a walk returns. Each of
  // them guards a different regression, named in its comment.
  const nested = (runStatus, outerStatus, innerStatus) => ({
    status: runStatus,
    nodes: [
      {
        id: "p",
        type: "subgraph",
        name: "Outer agent",
        node_execution: { id: "ne-p", status: "running" },
        sub_graph: {
          id: "sg",
          status: outerStatus,
          nodes: [
            {
              id: "i",
              type: "subgraph",
              name: "Inner agent",
              node_execution: { id: "ne-inner", status: "running" },
              sub_graph: {
                id: "sg-deep",
                status: innerStatus,
                nodes: [
                  {
                    id: "g",
                    type: "atomic",
                    name: "Grandchild",
                    node_execution: { id: "ne-g", status: "running" },
                  },
                ],
              },
            },
          ],
        },
      },
    ],
  });
  const runStatusOf = (data) => run("p__i__g", data).resolvedRunStatus;

  it("(a) gives the step the inner sub-agent's failure while the run and the outer sub-agent go on", () => {
    // A walk that checked only the first level would see `sg` running and
    // return the run's "running" (useResolvedExecution.js:97), so the step
    // would keep polling. A "failed" run status stops it polling
    // (NodeOutputDetail.test.jsx, "does not poll a RUNNING step row once the
    // run is failed").
    const data = nested("running", "running", "failed");
    expect(run("p__i__g", data)).toMatchObject({
      nodeExecutionId: "ne-g",
      resolvedExecutionId: "sg-deep",
      resolvedRunStatus: "failed",
    });
  });

  it.each([["running"], [undefined], ["success"]])(
    "(b) stops at the outer sub-agent's failure whatever the inner one reports (%s)",
    (innerStatus) => {
      // Fails on a walk that reads only the innermost sub-agent, or that
      // walks on past the first finished level.
      expect(runStatusOf(nested("running", "failed", innerStatus))).toBe(
        "failed",
      );
    },
  );

  it.each([
    ["running", "running"],
    [undefined, undefined],
    ["running", undefined],
    [undefined, "running"],
    ["PENDING", "running"],
  ])(
    "(c) keeps the run's running status while the sub-agents are live or report none (%s, %s)",
    (outerStatus, innerStatus) => {
      // Fails if a missing sub-agent status counted as finished: without the
      // `ownerStatus &&` guard (useResolvedExecution.js:95) the walk would
      // return undefined.
      expect(runStatusOf(nested("running", outerStatus, innerStatus))).toBe(
        "running",
      );
    },
  );

  it.each([
    ["running", "running"],
    ["running", "failed"],
    ["failed", "running"],
    [undefined, undefined],
  ])(
    "(d) returns a finished run's own status whatever the sub-agents report (%s, %s)",
    (outerStatus, innerStatus) => {
      // Fails if the walk also ran for a finished run (the early return at
      // useResolvedExecution.js:88-89): ("running", "failed") and
      // ("failed", "running") would then give "failed".
      expect(runStatusOf(nested("success", outerStatus, innerStatus))).toBe(
        "success",
      );
    },
  );

  // -----------------------------------------------------------------------
  // Memoization
  // -----------------------------------------------------------------------
  it("returns stable references when inputs do not change", () => {
    const { result, rerender } = renderHook(() =>
      useResolvedExecution({
        selectedNodeId: "node-1",
        executionData,
        executionId: EXEC_ID,
      }),
    );
    const first = result.current;
    rerender();
    const second = result.current;
    expect(first.nodeExecutionId).toBe(second.nodeExecutionId);
    expect(first.resolvedExecutionId).toBe(second.resolvedExecutionId);
  });
});
