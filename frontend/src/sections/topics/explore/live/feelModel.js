// How users feel, by request (overview.js:2085-2128): on the feel grouping
// the picture's rows are the requests (What users want), each bar split by
// how the user felt at the end, under one bar of every session by feeling.
// The Measure is a feeling's share; the server reads it per request
// (frustrated_share and its kin), with the average across every session as
// the read's total.

import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";

// The four feelings, in the bar's order, each with what it means in "What
// the colours mean" (overview.js:554) and its colour.
export const FEELINGS = [
  {
    id: "satisfied",
    label: "Satisfied",
    meaning: "gave thanks or praise, or said it worked",
  },
  {
    id: "neutral",
    label: "Neutral",
    meaning: "nothing they wrote shows a feeling",
  },
  {
    id: "confused",
    label: "Confused",
    meaning: "said they don't follow, or that the answer makes no sense",
  },
  {
    id: "frustrated",
    label: "Frustrated",
    meaning: "complained, said it is wrong, or asked again in annoyance",
  },
];
const FEELING_COLOURS = {
  satisfied: (status) => status.success.solid,
  neutral: (status) => status.neutral.solid,
  confused: (status) => status.warning.solid,
  frustrated: (status) => status.danger.solid,
};
/** A feeling's colour, from the theme. */
export const feelingColour = (theme, id) =>
  FEELING_COLOURS[id](theme.palette.status);

// Who decides how a session ended, the intro of "What the colours mean"
// (overview.js:557), and how the user felt: from their own words alone.
export const colourIntro = (one = "session") =>
  `When a ${one} ends, Topics reads the whole conversation and its tool results and picks one ending. Nobody labels them by hand. Open any conversation to see why it got its colour.`;
export const feelIntro = (one = "session") =>
  `When a ${one} ends, Topics reads what the user wrote and picks one feeling from their own words alone. Nobody labels them by hand. Open any conversation to see why it got its colour.`;

// The feel picture's measures, in the design's order (overview.js:2087).
export const FEEL_SHARES = [
  {
    id: "frustrated_share",
    feeling: "frustrated",
    label: "Frustrated share",
    detail: "Share of these sessions where the user ended frustrated",
  },
  {
    id: "satisfied_share",
    feeling: "satisfied",
    label: "Satisfied share",
    detail: "Share where the user ended satisfied",
  },
  {
    id: "confused_share",
    feeling: "confused",
    label: "Confused share",
    detail: "Share where the user ended confused",
  },
];

// A request is called out 5 points or more past the average, the wrong way.
export const CALL_OUT_POINTS = 5;

/**
 * The feel picture's Measure menu: the three shares, each with what it
 * reads in the project's words where the measures catalog has them.
 */
export function feelShareOptions(catalog) {
  const items = new Map(
    (catalog?.groups ?? [])
      .flatMap((group) => group.items ?? [])
      .map((item) => [item.id, item]),
  );
  return FEEL_SHARES.map((share) => ({
    id: share.id,
    label: items.get(share.id)?.label || share.label,
    detail: items.get(share.id)?.hint || share.detail,
  }));
}

/**
 * The sort the feel picture uses for the page's Sort: Most sessions and
 * Name A–Z as asked, else the chosen share (overview.js:2091-2094).
 */
export function feelSortId(sortId) {
  return sortId === "sessions" || sortId === "name" ? sortId : "measure";
}

/**
 * The feel picture's Sort menu: only the sorts it can draw, the chosen
 * share (highest first, lowest first for Satisfied), Most sessions and
 * Name A–Z. The outcome sorts of the other pictures have no meaning here.
 */
export function feelSorts(share, many = "sessions") {
  const lowest = share.feeling === "satisfied";
  return [
    {
      id: "measure",
      label: `${lowest ? "Lowest" : "Highest"} ${share.feeling} share`,
      detail: `${lowest ? "Least" : "Most"} ${share.feeling} first`,
    },
    { id: "sessions", label: `Most ${many}`, detail: "Biggest request first" },
    { id: "name", label: "Name A–Z" },
  ];
}

/**
 * The picture's heading tooltip, as the design words it (overview.js:2099),
 * naming the sort in use, and the dashed line only where one is drawn
 * (Frustrated and Satisfied; Confused sits inside the bar). `pool` words
 * whose average it is (feelPool).
 */
export function feelHow(
  share,
  sortId,
  average,
  many = "sessions",
  pool = `all ${many}`,
) {
  const word = share.feeling;
  const known = Number.isFinite(average);
  const lowest = word === "satisfied";
  let order = `${lowest ? "Lowest" : "Highest"} ${word} share first`;
  if (sortId === "name") order = "A to Z";
  if (sortId === "sessions") order = `Most ${many} first`;
  let line = "";
  if (averageAt(share, average) !== null)
    line = ` The dashed line is the average across ${pool} (${formatPercent(average)} ${word}).`;
  else if (known)
    line = ` Across ${pool}, ${formatPercent(average)} ended ${word}.`;
  return `Each bar is a kind of request; colour is how the user felt at the end. ${order}.${line} Feelings are read from the user's own words only; Neutral means they showed none. Click a bar to open that request; click the top bar to open a feeling.`;
}

/** The share the address asks for, else Frustrated share. */
export function feelShareOf(id) {
  return FEEL_SHARES.find((share) => share.id === id) ?? FEEL_SHARES[0];
}

/**
 * The top bar: every session in scope by feeling (the feel grouping's
 * totals), each with its share, and the feel topic it opens.
 */
export function feelingTotals(feelings, feelTopics = []) {
  const byName = new Map(
    (feelTopics ?? []).map((topic) => [
      String(topic.name ?? "").toLowerCase(),
      topic,
    ]),
  );
  const parts = FEELINGS.map(({ id, label }) => ({
    id,
    label,
    count: Number(feelings?.[id]) || 0,
    topic: byName.get(id) ?? null,
  }));
  const total = parts.reduce((sum, part) => sum + part.count, 0);
  return {
    total,
    parts: parts.map((part) => ({
      ...part,
      share: total ? part.count / total : 0,
    })),
  };
}

/**
 * The feel grouping's topics that no part of the top bar opens: those named
 * otherwise than a feeling ("Agent ignores user feedback").
 */
export const namedFeelTopics = (feelTopics) =>
  (feelTopics ?? []).filter(
    (topic) =>
      topic.sessions > 0 &&
      !FEELINGS.some(({ id }) => id === String(topic.name ?? "").toLowerCase()),
  );

/**
 * What the bars and shares are of: the sessions a feeling was read in, where
 * some gave no sign of one. `matched` is every session in scope.
 */
export function feelPool(total, matched, many = "sessions") {
  if (!(matched > total))
    return { label: `All ${formatCount(total)} ${many}`, words: `all ${many}` };
  return {
    label: `${formatCount(total)} of ${formatCount(matched)} ${many} with a feeling`,
    words: `the ${many} with a feeling`,
    tip: `In the other ${formatCount(matched - total)} the user gave no sign of how they felt, so no share counts them.`,
  };
}

// The catch-all Other goes last.
const otherLast = (topic) => (topic.id === "other" || topic.is_other ? 1 : 0);

/**
 * The rows: each request with its feelings, its share of the chosen
 * feeling and whether it sits 5 points or more past the average the wrong
 * way (above it, or below it for Satisfied). Other goes last and, being no
 * one kind of request, is never called out; the server's order is kept
 * otherwise.
 */
export function feelRows(topics, share, average) {
  const better = share.feeling === "satisfied";
  const rows = (topics ?? [])
    .filter((topic) => topic.sessions > 0)
    .map((topic) => {
      const counts = FEELINGS.map(
        ({ id }) => Number(topic.feelings?.[id]) || 0,
      );
      const read = counts.reduce((sum, n) => sum + n, 0);
      const own = Number(topic.feelings?.[share.feeling]) || 0;
      const value = Number.isFinite(topic.measure?.value)
        ? topic.measure.value
        : read
          ? own / read
          : null;
      const gap =
        Number.isFinite(value) && Number.isFinite(average)
          ? Math.round(100 * (better ? average - value : value - average))
          : null;
      return {
        topic,
        read,
        parts: FEELINGS.map(({ id, label }, i) => ({
          id,
          label,
          count: counts[i],
          share: read ? counts[i] / read : 0,
        })),
        value,
        callOut:
          gap !== null && gap >= CALL_OUT_POINTS && !topic.is_other
            ? gap
            : null,
      };
    });
  return rows
    .map((row, i) => ({ row, i }))
    .sort(
      (a, b) => otherLast(a.row.topic) - otherLast(b.row.topic) || a.i - b.i,
    )
    .map(({ row }) => row);
}

/**
 * Where the dashed average sits on a request's bar: Frustrated at the end
 * of the bar, so 100% less the average; Satisfied at its start; none for
 * Confused, which sits inside the bar.
 */
export function averageAt(share, average) {
  if (!Number.isFinite(average)) return null;
  if (share.feeling === "frustrated") return 1 - average;
  if (share.feeling === "satisfied") return average;
  return null;
}
