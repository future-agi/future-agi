import { format } from "date-fns";

// A report that compares two groups of its units by when they started: the
// days after a change (group A, "Prompt v2.4") against the days before it
// (group B, "earlier versions"). A change explanation's Report hands the two
// over; the report keeps them in its scope (`scope.compare`) and its page
// shows each category's share in either group from the run's own daily
// counts, so nothing is read again.

const LABEL_MAX = 80;

function isoPair(window) {
  if (!Array.isArray(window) || window.length !== 2) return null;
  const start = Date.parse(window[0]);
  const end = Date.parse(window[1]);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
    return null;
  }
  return [new Date(start).toISOString(), new Date(end).toISOString()];
}

function group(value) {
  const window = isoPair(value?.window);
  const label = String(value?.label ?? "")
    .trim()
    .slice(0, LABEL_MAX);
  return window && label ? { label, window } : null;
}

/**
 * The two groups a report compares, `{a, b}` each `{label, window}`, or
 * null when either is missing or unreadable.
 */
export function compareGroups(value) {
  const a = group(value?.a);
  const b = group(value?.b);
  return a && b ? { a, b } : null;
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

/** "Prompt v2.4 (Dec 9 – Dec 15) with earlier versions (Dec 2 – Dec 8)". */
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

/**
 * Each category's share in either group, from the run's daily counts:
 * `{a: {label, window, n}, b: {…}, rows: [{id, name, a, b, shareA,
 * shareB, delta}]}`, the rows that differ most first. Null for a report
 * that compares nothing; `rows` is empty when a group read no units.
 */
export function compareModel(run) {
  const groups = compareGroups(run?.scope?.compare);
  if (!groups) return null;
  const result = run?.result || {};
  const nA = countIn(result.totals?.daily, groups.a.window);
  const nB = countIn(result.totals?.daily, groups.b.window);
  const a = { ...groups.a, n: nA };
  const b = { ...groups.b, n: nB };
  if (!nA || !nB) return { a, b, rows: [] };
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
  return { a, b, rows };
}

/** "+12 pts" / "−4 pts" / "1 pt" for a change in share. */
export function pointsText(delta) {
  const points = Math.round((Number(delta) || 0) * 100);
  const size = Math.abs(points);
  const unit = size === 1 ? "pt" : "pts";
  if (!points) return "0 pts";
  return `${points > 0 ? "+" : "−"}${size} ${unit}`;
}
