/*
  The picture of a multi-agent call, as data: who is on it (caller,
  coordinator, workers in the order they first acted — the same order as the
  Participants lanes), what each one is doing right now, and the arrows.
*/

export const callerNodeOf = (name) => ({
  id: "caller",
  kind: "caller",
  name: name || "Caller",
  role: "Caller",
});

/* Caller, coordinator, then workers in the order they were handed work. */
export const graphNodesOf = (track, callerName) => {
  const coord = track?.coordinator;
  return [
    callerNodeOf(callerName),
    {
      id: coord?.id || "agent",
      kind: "coordinator",
      name: coord?.name || "Agent",
      role: "Coordinator",
    },
    ...[...(track?.workers || [])]
      .sort((a, b) => a.start - b.start)
      .map((w) => ({ id: w.id, kind: "worker", name: w.name, role: "Worker" })),
  ];
};

/* One word per participant: Idle · Speaking · Waiting · Working · Done · No answer. */
export const stateOfNode = (node, { track, lastTurn, live }) => {
  if (node.kind === "worker") {
    const w = track?.workers.find((x) => x.id === node.id);
    if (!w) return "Idle";
    if (w.done) return w.state === "timeout" ? "No answer" : "Done";
    return "Working";
  }
  if (!live) return "Idle";
  const working = (track?.workers || []).some((w) => !w.done);
  if (node.kind === "caller")
    return lastTurn && lastTurn.role !== "agent" ? "Speaking" : "Idle";
  if (lastTurn?.role === "agent") return "Speaking";
  return working ? "Waiting" : "Idle";
};

/* The caller's ask first, then each hand-off and return as it fell. */
export const graphArrowsOf = ({ nodes, track, hasTurns, callerName }) => [
  ...(hasTurns && nodes[1]
    ? [
        {
          kind: "handoff",
          from: "caller",
          to: nodes[1].id,
          label: `${callerName || "Caller"} → ${nodes[1].name}`,
        },
      ]
    : []),
  ...(track?.markers || []),
];

/*
  The same picture from a finished call's sequence (participantsSequence):
  its lanes are the people, its hand-offs are the arrows (once each, with the
  way back dashed, or red when no answer came), and each worker ends Done or
  No answer.
*/
export const graphOfSequence = (seq) => {
  if (!seq) return null;
  const nodes = seq.lanes.map((l) => ({
    id: l.id,
    kind:
      l.role === "Caller"
        ? "caller"
        : l.role === "Coordinator"
          ? "coordinator"
          : "worker",
    name: l.name,
    role: l.role,
  }));
  const lane = (id) => nodes.find((n) => n.id === id);
  const seen = new Set();
  const arrows = [];
  const add = (kind, from, to) => {
    const key = `${kind}|${from}|${to}`;
    if (seen.has(key) || !lane(from) || !lane(to)) return;
    seen.add(key);
    arrows.push({
      kind,
      from,
      to,
      label: `${lane(from).name} → ${lane(to).name}`,
    });
  };
  const noAnswer = new Set();
  seq.steps.forEach((s) => {
    if (s.kind === "tool" || !s.to) return;
    add("handoff", s.from, s.to);
    if (s.answer?.kind === "answer") add("return", s.to, s.from);
    else if (s.answer?.kind === "none" && s.answer.bad) {
      add("timeout", s.to, s.from);
      noAnswer.add(s.to);
    }
  });
  const states = Object.fromEntries(
    nodes.map((n) => [
      n.id,
      n.kind !== "worker" ? "Idle" : noAnswer.has(n.id) ? "No answer" : "Done",
    ]),
  );
  const reach = Math.max(
    1,
    ...arrows.map((a) =>
      Math.abs(
        nodes.findIndex((n) => n.id === a.to) -
          nodes.findIndex((n) => n.id === a.from),
      ),
    ),
  );
  return { nodes, arrows, states, reach };
};
