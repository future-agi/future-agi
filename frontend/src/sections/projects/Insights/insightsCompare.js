import { format } from "date-fns";

// A report that compares two groups of its units. A change explanation's
// Report hands the two over and the report keeps them in its scope
// (`scope.compare`):
// - split by what each unit ran (`split`): the units that ran a prompt
//   version (group A, "Prompt v2.4") against the ones that ran an earlier
//   version of its template (group B), or a model against the others. The
//   server draws half the sample from each group, and the run's contrast
//   (`result.contrast`) says what differs, with units of both groups.
// - or by when each unit started: the days after a change against the days
//   before it, each category's share in either group read from the run's
//   own daily counts, so nothing is read again.

const LABEL_MAX = 80;
const VALUE_MAX = 255;
// What a split can be by: a prompt version (its id) or a model.
const SPLIT_LANES = ["prompt", "model"];

function isoPair(window) {
  if (!Array.isArray(window) || window.length !== 2) return null;
  const start = Date.parse(window[0]);
  const end = Date.parse(window[1]);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
    return null;
  }
  return [new Date(start).toISOString(), new Date(end).toISOString()];
}

// The split, with the days it reads each unit over when it has them (rows
// handed over by id have none of their own).
function splitOf(value) {
  const lane = value?.lane;
  const id = String(value?.value ?? "")
    .trim()
    .slice(0, VALUE_MAX);
  if (!SPLIT_LANES.includes(lane) || !id) return null;
  const window = isoPair(value?.window);
  return window ? { lane, value: id, window } : { lane, value: id };
}

// A group needs its days unless a split tells the groups apart.
function group(value, needsDays) {
  const window = isoPair(value?.window);
  const label = String(value?.label ?? "")
    .trim()
    .slice(0, LABEL_MAX);
  if (!label) return null;
  if (window) return { label, window };
  return needsDays ? null : { label };
}

/**
 * The two groups a report compares, `{a, b, split?}`, each group `{label,
 * window?}`, or null when either is missing or unreadable. Without a split
 * each group needs its days.
 */
export function compareGroups(value) {
  const split = splitOf(value?.split);
  const a = group(value?.a, !split);
  const b = group(value?.b, !split);
  if (!a || !b) return null;
  return split ? { a, b, split } : { a, b };
}

/** The scope a report is saved with, carrying its groups when it has two. */
export function withCompare(scope, compare) {
  const groups = compareGroups(compare);
  return groups ? { ...scope, compare: groups } : scope;
}

/** "Dec 9 – Dec 15" for a group's [start, end) window. */
export function groupDays(window) {
  const pair = isoPair(window);
  if (!pair) return "";
  const first = format(new Date(pair[0]), "MMM d");
  const last = format(new Date(Date.parse(pair[1]) - 1), "MMM d");
  return first === last ? first : `${first} – ${last}`;
}

/**
 * "Prompt v2.4 (Dec 9 – Dec 15) with earlier versions (Dec 2 – Dec 8)"; a
 * split names only the groups ("Prompt v2.4 with earlier versions").
 */
export function compareText(compare) {
  const groups = compareGroups(compare);
  if (!groups) return "";
  const side = ({ label, window }) => {
    const days = groupDays(window);
    return days ? `${label} (${days})` : label;
  };
  return `${side(groups.a)} with ${side(groups.b)}`;
}

const DAY_MS = 24 * 60 * 60 * 1000;

// A day's count (a UTC day) belongs to the group whose window holds its
// middle, so a day split by the change goes to the side with most of it.
function countIn(daily, window) {
  const start = Date.parse(window[0]);
  const end = Date.parse(window[1]);
  return Object.entries(daily || {}).reduce((total, [day, count]) => {
    const middle = Date.parse(`${day}T00:00:00Z`) + DAY_MS / 2;
    return middle >= start && middle < end
      ? total + (Number(count) || 0)
      : total;
  }, 0);
}

const numberOf = (value) =>
  Number.isFinite(Number(value)) ? Number(value) : 0;
const ids = (value) => (Array.isArray(value) ? value.map(String) : []);

// The run's contrast (`result.contrast`, ee/agenthub/insights/contrast.py):
// each group's size, each top category's share of either group, and a
// statement per difference with the units of either group it cites.
function contrastModel(groups, contrast) {
  const a = { ...groups.a, n: numberOf(contrast.groups?.a?.n) };
  const b = { ...groups.b, n: numberOf(contrast.groups?.b?.n) };
  const rows = (Array.isArray(contrast.rows) ? contrast.rows : [])
    .filter((row) => row?.id && !row.parent_id)
    .map((row) => ({
      id: String(row.id),
      name: row.name || "Unnamed",
      a: numberOf(row.a?.k),
      b: numberOf(row.b?.k),
      shareA: numberOf(row.a?.value),
      shareB: numberOf(row.b?.value),
      delta: numberOf(row.delta),
    }));
  const differences = new Map(
    (Array.isArray(contrast.differences) ? contrast.differences : []).map(
      (difference) => [difference?.id, difference],
    ),
  );
  const statements = (
    Array.isArray(contrast.statements) ? contrast.statements : []
  )
    // A report saved before the run kept to the differences that hold also
    // has those that chance alone can give: they are no findings.
    .filter(
      (statement) =>
        statement?.headline &&
        differences.get(statement.difference_id)?.notable === true,
    )
    .map((statement) => ({
      id: String(statement.difference_id ?? statement.headline),
      headline: String(statement.headline),
      detail: statement.detail ? String(statement.detail) : "",
      refsA: ids(statement.refs_a),
      refsB: ids(statement.refs_b),
    }));
  // Both groups were read and no gap the run says holds: it leaves out one
  // under 5 points even when that is larger than chance.
  const alike = rows.length > 0 && !statements.length;
  return { a, b, rows, statements, alike };
}

/**
 * Each category's share in either group: `{a: {label, window?, n}, b: {…},
 * rows: [{id, name, a, b, shareA, shareB, delta}], statements: [{id,
 * headline, detail, refsA, refsB}], alike?}`, the rows that differ most
 * first; `alike` when the run found no difference of 5 points or more larger
 * than chance. A split is read from the run's contrast; groups by days from
 * the run's daily counts, with no statements. Null for a report that
 * compares nothing, or a split run with no contrast yet; `rows` is empty
 * when a group read no units.
 */
export function compareModel(run) {
  const groups = compareGroups(run?.scope?.compare);
  if (!groups) return null;
  const contrast = run?.result?.contrast;
  if (contrast && typeof contrast === "object" && contrast.groups) {
    return contrastModel(groups, contrast);
  }
  if (groups.split) return null;
  const result = run?.result || {};
  const nA = countIn(result.totals?.daily, groups.a.window);
  const nB = countIn(result.totals?.daily, groups.b.window);
  const a = { ...groups.a, n: nA };
  const b = { ...groups.b, n: nB };
  if (!nA || !nB) return { a, b, rows: [], statements: [] };
  const rows = (result.categories || [])
    .map((category) => {
      const inA = countIn(category?.stats?.daily, groups.a.window);
      const inB = countIn(category?.stats?.daily, groups.b.window);
      const shareA = inA / nA;
      const shareB = inB / nB;
      return {
        id: String(category?.id ?? ""),
        name: category?.name || "Unnamed",
        a: inA,
        b: inB,
        shareA,
        shareB,
        delta: shareA - shareB,
      };
    })
    .filter((row) => row.id && row.a + row.b > 0)
    .sort(
      (x, y) =>
        Math.abs(y.delta) - Math.abs(x.delta) || x.name.localeCompare(y.name),
    );
  return { a, b, rows, statements: [] };
}

/** "+12 pts" / "−4 pts" / "1 pt" for a change in share. */
export function pointsText(delta) {
  const points = Math.round((Number(delta) || 0) * 100);
  const size = Math.abs(points);
  const unit = size === 1 ? "pt" : "pts";
  if (!points) return "0 pts";
  return `${points > 0 ? "+" : "−"}${size} ${unit}`;
}
