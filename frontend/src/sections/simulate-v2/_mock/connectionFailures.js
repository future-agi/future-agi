/*
  Two connection failures from the plan's failures table (connect.md §7),
  staged on an agent with ?demo=1 (values.stagedCheck) and applied on top
  of the connection check's own results:

  - Unknown event shape: the reply came as events the adapter can't read.
    Show observed against supported, and never make up a reply.
  - Required evidence absent: the conversation works, but the tool events a
    check reads never arrived. Name the checks it affects; leave them
    unscored, never failed.
*/
const replaceResult = (results, id, patch) =>
  results.map((r) => (r.id === id ? { ...r, ...patch } : r));

export const STAGED_CHECKS = {
  events: {
    title: "Events it can't read",
    body: "The reply comes as events this adapter doesn't read",
    toast: "Staged — test the connection to see it.",
  },
  evidence: {
    title: "Tool events missing",
    body: "The conversation works, but no tool events arrive",
    toast: "Staged — test the connection to see it.",
  },
};

/** The check's results with any staged failure applied: { results, passed }. */
export const withStagedFailures = (out, agent, tools = []) => {
  /* Saved as { kind }: an object stays off the Connections value rows. */
  const staged = agent?.values?.stagedCheck?.kind || null;
  if (!staged || !out?.results) return out;
  let results = out.results;
  if (staged === "events")
    results = replaceResult(results, "replies", {
      state: "failed",
      detail:
        "Connected, but the reply came as events this adapter can't read. No reply was assumed.",
      log: [
        "Observed   custom.delta events · 14 frames · schema agent-stream/0.3",
        "Supported  one JSON reply with a reply field · chat.completion.chunk events",
        "Reply      not read",
      ],
      repair: { id: "reply", label: "Map the reply" },
      probe: undefined,
    });
  if (staged === "evidence") {
    const tool = tools[0] || "lookup_order";
    results = replaceResult(results, "tools", {
      state: "failed",
      detail: `The conversation works, but no tool events arrived, so checks that read ${tool}'s result can't be scored. They stay unscored, not failed.`,
      log: [
        `Expected   ${tool} tool spans (traceAI or OpenTelemetry)`,
        "Received   0 tool spans in 2 turns",
        `Affected   checks that read ${tool}'s result · not scored`,
      ],
      repair: { id: "tracing", label: "Set up tracing" },
    });
  }
  return {
    ...out,
    results,
    passed: results.every((r) => r.state !== "failed"),
  };
};
