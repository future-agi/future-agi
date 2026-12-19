// Evals vs users, day by day: where each release and the eval's own version
// change fall on the chart, and which days the "Missed" wedge covers.

const DAY_MS = 24 * 60 * 60 * 1000;

// The wedge: days the eval sits 10+ points over what users got.
export const EVAL_MISS_GAP = 0.1;
// A release users stepped down on by 5+ points (their mean after it against
// before it) ties the wedge to the gap it opened.
export const RELEASE_STEP = 0.05;
// The gap the eval and users had before, from the chart's first days.
const BASE_DAYS = 3;

const finite = (value) => typeof value === "number" && Number.isFinite(value);
const mean = (values) =>
  values.length ? values.reduce((sum, v) => sum + v, 0) / values.length : null;
const outcomes = (days) => days.map((d) => d?.outcome).filter(finite);

/** A day's start in ms from its date ("2026-12-05"), or null. */
function dayStart(day) {
  const t = Date.parse(String(day?.date ?? ""));
  return Number.isFinite(t) ? t : null;
}

/**
 * Where a time in ms falls on the day series, as a fractional day index
 * (0 is the first day's start, which the chart draws at its left edge; the
 * chart draws a time on its last day at its right edge); null when it is
 * outside the days drawn or the days cannot be read.
 */
export function dayPosition(series, t) {
  const days = Array.isArray(series) ? series : [];
  if (days.length < 2 || !finite(t)) return null;
  const first = dayStart(days[0]);
  if (first === null) return null;
  const at = (t - first) / DAY_MS;
  return at < 0 || at >= days.length ? null : at;
}

/** The day a time falls on: the index of the day series row it is inside. */
const dayIndex = (position) => Math.floor(position);

/**
 * The marks the chart draws: the releases (`{ id, name, t }`) inside its
 * days and the eval's version change (`{ label, at }`), each on its own
 * day's point (`at`, the day's index), as its label and hover name that
 * day, oldest first.
 */
export function chartMarks(series, releases, evalChange) {
  const marks = [];
  (Array.isArray(releases) ? releases : []).forEach((release) => {
    const at = dayPosition(series, release?.t);
    if (at !== null && release?.name) {
      marks.push({
        key: `release-${release.id ?? release.t}`,
        kind: "release",
        name: release.name,
        t: release.t,
        at: dayIndex(at),
      });
    }
  });
  const changed = Date.parse(String(evalChange?.at ?? ""));
  const evalAt = dayPosition(series, changed);
  const evalName = String(evalChange?.label ?? "").trim();
  if (evalAt !== null && evalName) {
    marks.push({
      key: `eval-${changed}`,
      kind: "eval",
      name: evalName,
      t: changed,
      at: dayIndex(evalAt),
    });
  }
  return marks.sort((a, b) => a.at - b.at || a.t - b.t);
}

/**
 * The release users stepped down on: the first release mark after which
 * their mean is 5+ points below their mean before it, as `{ index, mark }`
 * with the first day after it; null when none did.
 */
export function releaseStep(series, marks) {
  const days = Array.isArray(series) ? series : [];
  for (const mark of marks ?? []) {
    if (mark.kind !== "release") continue;
    const index = dayIndex(mark.at) + 1;
    if (index <= 0 || index >= days.length) continue;
    const before = mean(outcomes(days.slice(0, index)));
    const after = mean(outcomes(days.slice(index)));
    // Rounding in the means never decides a step.
    const fell = before !== null && after !== null ? before - after : null;
    if (fell !== null && fell >= RELEASE_STEP - 1e-9) {
      return { index, mark };
    }
  }
  return null;
}

/**
 * The days the "Missed" wedge covers, as unbroken runs of day indexes (a
 * run needs two days to draw). With a release users stepped down on, only
 * the days from it on whose gap opened 10+ points past the gap the first
 * days had, as the design counts it; else every day the eval sits 10+
 * points over users.
 */
export function missedRuns(series, step = null) {
  const days = Array.isArray(series) ? series : [];
  const gap = (day) =>
    finite(day?.outcome) && finite(day?.eval) ? day.eval - day.outcome : null;
  let base = 0;
  let from = 0;
  if (step) {
    const gaps = days.slice(0, step.index).map(gap);
    base = mean(gaps.filter((g) => g !== null).slice(0, BASE_DAYS)) ?? 0;
    from = step.index;
  }
  const runs = [];
  let run = [];
  days.forEach((day, i) => {
    const g = gap(day);
    if (i >= from && g !== null && g - base >= EVAL_MISS_GAP - 1e-9) {
      run.push(i);
    } else {
      if (run.length) runs.push(run);
      run = [];
    }
  });
  if (run.length) runs.push(run);
  return runs.filter((r) => r.length > 1);
}

/**
 * The days a series covers, `{ start, end }` as ISO times (the end the start
 * of the day after its last), for reading the releases on them; null when
 * there are none.
 */
export function seriesWindow(series) {
  const days = Array.isArray(series) ? series : [];
  const first = dayStart(days[0]);
  const last = dayStart(days.at(-1));
  if (first === null || last === null || last < first) return null;
  return {
    start: new Date(first).toISOString(),
    end: new Date(last + DAY_MS).toISOString(),
  };
}

const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec";
const utcDayText = (t) => {
  const d = new Date(t);
  return `${MONTHS.split(" ")[d.getUTCMonth()]} ${d.getUTCDate()}`;
};

/**
 * The marks in words, for the chart's accessible name: ". Releases: Prompt
 * v2.4 on Dec 11. Eval changed: Tone v4 on Dec 9"; "" with none.
 */
export function marksWords(marks) {
  const list = Array.isArray(marks) ? marks : [];
  const on = (mark) => `${mark.name} on ${utcDayText(mark.t)}`;
  const releases = list.filter((mark) => mark.kind === "release").map(on);
  const changes = list.filter((mark) => mark.kind === "eval").map(on);
  return [
    releases.length ? `Releases: ${releases.join(", ")}` : "",
    changes.length ? `Eval changed: ${changes.join(", ")}` : "",
  ]
    .filter(Boolean)
    .map((part) => `. ${part}`)
    .join("");
}

/**
 * The marks on a day, for its hover: "Prompt v2.4", "Tone v4 (eval
 * changed)".
 */
export function marksOnDay(marks, index) {
  return (marks ?? [])
    .filter((mark) => dayIndex(mark.at) === index)
    .map((mark) =>
      mark.kind === "eval" ? `${mark.name} (eval changed)` : mark.name,
    );
}
