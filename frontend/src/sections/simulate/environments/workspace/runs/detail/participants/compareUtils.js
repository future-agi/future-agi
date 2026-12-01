import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { SEQUENCE_COPY as S } from "./sequence.constants";

const partyId = (kind, id) => (kind === "worker" ? `worker:${id}` : kind);

// Each lane named and labelled as the call's own diagram does (`sequenceOf`): the caller by the scenario's persona.
const laneOf = (kind, id, name, callerName) =>
  ({
    caller: { name: callerName || S.caller, role: S.caller },
    coordinator: { name: name || S.unknownCoordinator, role: S.coordinator },
    worker: { name: name || id, role: S.worker },
  })[kind] ?? { name: S.unknownLane, role: S.unknownRole };

/**
 * The lanes and rows to draw for two trials put side by side by the trial-routes endpoint (`compare`): every column
 * either trial took, its lanes, and each trial's cell there. The server decides which rows went the same way.
 * @param {object} routes The trial-routes response with `comparison`.
 * @param {?string} [callerName] The scenario persona's name, for the caller's lane.
 * @returns {{lanes: Array<{id: string, name: string, role: string}>, rows: Array<object>}}
 */
export const compareRowsOf = (routes, callerName = null) => {
  const { trials, columns, comparison } = routes;
  const [a, b] = comparison.trials.map(
    (number) => trials.find((one) => one.number === number)?.cells ?? [],
  );
  const lanes = [];
  const lane = (kind, id, name) => {
    const key = partyId(kind, id);
    if (!lanes.some((one) => one.id === key))
      lanes.push({ id: key, ...laneOf(kind, id, name, callerName) });
    return key;
  };
  const rows = comparison.rows.map(({ column, same, differs = null }) => {
    const col = columns[column];
    return {
      column,
      same,
      differs,
      kind: col.kind,
      tool: col.tool,
      from: lane(col.from_kind, col.from_id, col.from_name),
      to:
        col.kind === "tool_call"
          ? null
          : lane(col.to_kind, col.to_id, col.to_name),
      a: a[column],
      b: b[column],
    };
  });
  // The caller's lane first, as in the call's own diagram.
  lanes.sort((x, y) => (y.id === "caller") - (x.id === "caller"));
  return { lanes, rows };
};

/** How a trial's cell reads in a row: its end, or how many times it went there. */
export const cellWords = (cell) =>
  cell.state === "repeated" ? C.times(cell.count) : C.cell[cell.state];

/** A cell whose end is a problem: drawn in the error colour. */
export const cellBad = (cell) =>
  ["failed", "refused", "no_answer", "cut_off"].includes(cell.state) ||
  cell.states.some((one) => one !== "step");
