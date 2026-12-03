/*
  A call's shape, drawn from its turns: who spoke when, and where it went wrong.

  A simulated call has no recording, so the timing is worked out from the
  transcript — longer lines take longer, and the same turn always lands in the
  same place. A hosted call would read the same shape from its stereo recording
  (one channel per speaker). Markers:
    flag  the turn the scenario failed on
    tool  the agent called a tool
    pause a long silence before the agent answered
    cutin the caller spoke over the agent
*/
import { hashSeed } from "../../_mock/runStream";

const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n));

export const fmtTime = (s) => {
  const t = Math.max(0, Math.floor(s));
  return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
};

/** { turns: [{ id, role, text, start, end, failed }], markers: [{ kind, at, label }], total } */
export const timelineOf = (steps = [], calls = []) => {
  const turns = [];
  const markers = [];
  let cursor = 0.4;
  steps.forEach((s, i) => {
    const h = hashSeed(`${s.id}:tl`) % 100;
    const dur = clamp(String(s.text || "").length / 13, 1.2, 9);
    const prev = turns[turns.length - 1];
    let start = cursor;
    if (s.role === "agent") {
      /* A long silence before the agent answers. */
      if (prev && prev.role !== "agent" && h < 14) {
        const gap = 2.6 + (h % 5) * 0.4;
        markers.push({
          kind: "pause",
          at: cursor,
          to: cursor + gap,
          label: `${gap.toFixed(1)} s pause before the agent answered`,
        });
        start = cursor + gap;
      } else start = cursor + 0.25 + (h % 4) * 0.12;
    } else if (prev && prev.role === "agent" && h < 10) {
      /* The caller speaks over the end of the agent's line. */
      start = Math.max(0.4, cursor - 0.9);
      markers.push({
        kind: "cutin",
        at: start,
        label: "Caller spoke over the agent",
      });
    } else start = cursor + 0.3 + (h % 5) * 0.14;
    const end = start + dur;
    turns.push({
      id: s.id,
      index: i,
      role: s.role,
      text: s.text,
      start,
      end,
      failed: !!s.failedHere,
    });
    if (s.failedHere)
      markers.push({ kind: "flag", at: start, label: "Where it went wrong" });
    cursor = Math.max(cursor, end);
  });
  /* Tool calls sit at the end of the agent's turns, in order. */
  const agentTurns = turns.filter((t) => t.role === "agent").slice(1);
  (calls || []).slice(0, agentTurns.length).forEach((c, j) => {
    markers.push({
      kind: "tool",
      at: agentTurns[j].end - 0.2,
      label: `${c.name}${c.ms ? ` · ${c.ms} ms` : ""}`,
    });
  });
  markers.sort((a, b) => a.at - b.at);
  return { turns, markers, total: Math.max(cursor, 1) };
};

/** Bar heights for one turn, 0..1, stable for the same turn. */
export const barsOf = (turn, perSecond = 6) => {
  const n = Math.max(3, Math.round((turn.end - turn.start) * perSecond));
  return Array.from({ length: n }, (_, i) => {
    const h = hashSeed(`${turn.id}:${i}`) % 1000;
    const swell = Math.sin((Math.PI * (i + 0.5)) / n);
    return clamp(0.25 + (h / 1000) * 0.55 + swell * 0.2, 0.15, 1);
  });
};

/*
  The participants on the same clock. A run's workers keep their own seconds
  (participantsOf); here they are mapped onto the call's turns so a hand-off
  lands after the caller finished asking and a worker's bar ends before the
  coordinator's reply. A worker that never answered runs to the end of the call.
  Without observed events there is nothing to draw — declared workers are not
  proof they ran.

  { coordinator: { id, name }, workers: [{ id, name, parent, start, end, state,
    ticks: [{ at, label, bad }] }], markers: [{ kind: handoff|return|timeout,
    at, from, to, label }] }
*/
export const trackOf = (p, fullTl) => {
  if (!p?.observed || !p.coordinator) return null;
  const ws = (p.workers || []).filter((w) => w.delegatedAt != null);
  if (!ws.length || !fullTl?.turns?.length) return null;
  const firstAsk = fullTl.turns.find(
    (u) => u.role !== "agent" && u.role !== "actor",
  );
  const lead = firstAsk ? firstAsk.end + 0.3 : 0.8;
  const last = Math.max(fullTl.total - 0.3, lead + 1);
  const t0 = Math.min(...ws.map((w) => w.delegatedAt));
  const finite = ws.flatMap((w) => [
    w.delegatedAt,
    ...(w.calls || []).map((c) => c.at),
    ...(w.state === "timeout" ? [] : [w.endedAt]),
  ]);
  const t1 = Math.max(...finite, t0 + 1) + 0.9;
  const at = (s) =>
    clamp(lead + ((s - t0) / (t1 - t0)) * (last - lead), lead, last);
  const coord = p.coordinator;
  const nameOf = (id) =>
    id === coord.id ? coord.name : ws.find((w) => w.id === id)?.name || id;
  const workers = ws.map((w) => ({
    id: w.id,
    name: w.name,
    parent: w.parentId || coord.id,
    start: at(w.delegatedAt),
    end: w.state === "timeout" ? last : at(w.endedAt),
    state: w.state,
    ticks: (w.calls || []).map((c) => ({
      at: at(c.at),
      label: `${c.name}${c.blocked ? " · blocked" : c.failed ? " · failed" : ""}`,
      bad: !!(c.blocked || c.failed || c.output == null),
    })),
  }));
  const markers = workers.flatMap((w) => [
    {
      kind: "handoff",
      at: w.start,
      from: w.parent,
      to: w.id,
      label: `${nameOf(w.parent)} → ${w.name}`,
    },
    w.state === "timeout"
      ? {
          kind: "timeout",
          at: w.end,
          from: w.id,
          to: w.parent,
          label: `${w.name} timed out`,
        }
      : {
          kind: "return",
          at: w.end,
          from: w.id,
          to: w.parent,
          label: `${w.name} → ${nameOf(w.parent)}`,
        },
  ]);
  return { coordinator: coord, workers, markers };
};

/** The same track as of `head` seconds: bars cut at the playhead, later hand-offs left out. */
export const trackAt = (track, head) => {
  if (!track) return null;
  const k = head + 0.05;
  return {
    coordinator: track.coordinator,
    workers: track.workers
      .filter((w) => w.start <= k)
      .map((w) => ({
        ...w,
        end: Math.min(w.end, head),
        done: w.end <= k,
        ticks: w.ticks.filter((c) => c.at <= k),
      })),
    markers: track.markers.filter((m) => m.at <= k),
  };
};
