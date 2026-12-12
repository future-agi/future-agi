// The endpoint's authorized steps are the only evidence shown in every depth.
// UI ids include the trace; the inspector receives the original storage ids.
export const evidenceId = (traceId, spanId) =>
  JSON.stringify([traceId, spanId]);

export function evidenceTree(trial) {
  if (!Array.isArray(trial?.trace_spans)) return null;
  const spans = new Map(
    trial.trace_spans.map((s) => [evidenceId(s.trace_id, s.id), s]),
  );
  const children = (trial.steps ?? []).flatMap((step) => {
    const id = evidenceId(step.trace_id, step.id);
    const span = spans.get(id);
    if (!span) return [];
    return [
      {
        observation_span: {
          ...span,
          trace: span.trace_id,
          project: trial.project_id,
          id,
          source_span_id: span.id,
          source_parent_span_id: span.parent_span_id,
          parent_span_id: "comparison-evidence",
          span_attributes: { ...span.span_attributes, step: step.n },
        },
        children: [],
      },
    ];
  });
  if (!children.length) return [];
  const starts = children
    .map((e) => Date.parse(e.observation_span.start_time))
    .filter(Number.isFinite);
  const ends = children
    .map(({ observation_span: s }) => {
      const end = Date.parse(s.end_time);
      return Number.isFinite(end)
        ? end
        : Date.parse(s.start_time) + (s.latency_ms ?? 0);
    })
    .filter(Number.isFinite);
  const start = starts.length ? Math.min(...starts) : null;
  const end = ends.length ? Math.max(...ends) : start;
  return [
    {
      observation_span: {
        id: "comparison-evidence",
        name: "Recorded steps",
        observation_type: "span",
        start_time: start == null ? null : new Date(start).toISOString(),
        end_time: end == null ? null : new Date(end).toISOString(),
        latency_ms:
          start == null || end == null ? null : Math.max(0, end - start),
      },
      children,
    },
  ];
}

export function inspectionOf(tree, id) {
  const all = [];
  const walk = (entries) =>
    (entries ?? []).forEach((entry) => {
      all.push(entry);
      walk(entry.children);
    });
  walk(tree);
  const hit = all.find((e) => e.observation_span?.id === id);
  if (!hit) return null;
  const selected = hit.observation_span;
  // Prototype/older trace trees already use storage ids.
  if (!selected.source_span_id) {
    return selected.id === "comparison-evidence"
      ? null
      : { entry: hit, tree };
  }
  const members = all.filter(
    (e) =>
      e.observation_span?.trace_id === selected.trace_id &&
      e.observation_span?.source_span_id,
  );
  const entries = members.map((e) => ({
    ...e,
    observation_span: {
      ...e.observation_span,
      id: e.observation_span.source_span_id,
      parent_span_id: e.observation_span.source_parent_span_id,
    },
    children: [],
  }));
  // Keep the comparison's flat step order; no excluded parent is reintroduced.
  return {
    entry: entries.find((e) => e.observation_span.id === selected.source_span_id),
    tree: entries,
    traceId: selected.trace_id,
    qualified: true,
  };
}
