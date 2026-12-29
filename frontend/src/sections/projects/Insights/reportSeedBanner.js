import { format } from "date-fns";
import { paths } from "src/routes/paths";
import { compareGroups } from "./insightsCompare";

// The banner over a hand-off into the hub's New report: where it came from
// and the way back, as the design words each source:
//   From Topics: <grouping> · <topic>                    Back to topic
//   From Ask: <question>                                 Back to the answers
//   From this report: <category>                         Back to the report
//   From <explanation>                          Back to the explanation
// Each hand-off says it in its `back` ({label, href, from}); an explanation's
// is built here from what its seed carries (its question, the split or the
// days it compares, and its id).

// The seed source an explanation's hand-offs carry (topics/why/whyApi.js).
export const EXPLANATION_SOURCE = "Change explanation";
// What the other side of a version split is called (as whyApi words it).
const OTHER_SIDE = { prompt: "other versions", model: "other models" };

const inApp = (href) =>
  typeof href === "string" && href.startsWith("/") && !href.startsWith("//");

// "Nov 26 – Dec 2" for an [start, end) pair of ISO times; "" when unreadable.
function daysText(range) {
  if (!Array.isArray(range)) return "";
  const start = Date.parse(range[0]);
  const end = Date.parse(range[1]);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) {
    return "";
  }
  const first = format(new Date(start), "MMM d");
  const last = format(new Date(end - 1), "MMM d");
  return first === last ? first : `${first} – ${last}`;
}

// The page a hand-off leaves, as react-router's location gives it.
const addressOf = (place) => `${place?.pathname || ""}${place?.search || ""}`;

/** The way back a report from an Ask run's answers carries. */
export const askReportBack = (place, question) => ({
  label: "Back to the answers",
  href: addressOf(place),
  from: `From Ask: ${question}`,
});

/** The way back a report from one of a report's categories carries. */
export const categoryReportBack = (place, category) => ({
  label: "Back to the report",
  href: addressOf(place),
  from: `From this report: ${category}`,
});

/**
 * What a report from an explanation compares: "Prompt v2.4 with other
 * versions" where it splits by version, else the days after the change
 * with the days before; "" when the seed names neither.
 */
export function comparesText(seed) {
  const split = seed?.split;
  if (split?.label) {
    return `${split.label} with ${OTHER_SIDE[split.lane] || "the rest"}`;
  }
  const after = daysText(seed?.windows?.after);
  const before = daysText(seed?.windows?.before);
  return after && before ? `${after} with ${before}` : "";
}

/**
 * The banner for a hand-off in the hub: `{text, label, href}`, with `href`
 * "" where there is no way back, or null when the hand-off says nothing of
 * where it came from, or its way back leaves the app.
 */
export function seedBanner(seed, projectId) {
  if (!seed) return null;
  if (seed.source === EXPLANATION_SOURCE) {
    // "· compares <A> with <B>", as the design words it, only for a report
    // that reads the two sides as groups (the seed carries them); any other
    // report from an explanation reads one population and promises none.
    const own = inApp(seed.back?.href) ? seed.back.href : "";
    const saved =
      seed.explanationId && projectId
        ? paths.dashboard.insightsHub.why(projectId, seed.explanationId)
        : "";
    const groups = compareGroups(seed.compare);
    const from = `From ${seed.title || "the explanation"}`;
    return {
      text: groups
        ? `${from} · compares ${groups.a.label} with ${groups.b.label}`
        : from,
      label: "Back to the explanation",
      href: own || saved,
    };
  }
  const back = seed.back;
  if (!back?.from || !inApp(back.href)) return null;
  return { text: back.from, label: back.label || "Back", href: back.href };
}
