// The measures a Topics view can show while it reads Insights reports. Each
// one reads a topic's facts (see topicsFromUnits.js) and gives null when the
// report does not carry what it needs.

const ALL_LENSES = ["want", "short", "feel"];

const rateOf = (facts, part) =>
  facts?.outcomes && facts.sessions
    ? part(facts.outcomes) / facts.sessions
    : null;

export const MEASURES = [
  {
    id: "resolution_rate",
    label: "Resolution rate",
    unit: "pct",
    higher_is_better: true,
    lenses: ALL_LENSES,
    value: (f) => rateOf(f, (o) => o.resolved),
  },
  {
    id: "ended_badly",
    label: "Ended badly",
    unit: "pct",
    higher_is_better: false,
    lenses: ALL_LENSES,
    hint: "Escalated or unresolved: handed to a person, or ended without what the user came for.",
    value: (f) => rateOf(f, (o) => o.escalated + o.unresolved),
  },
  {
    id: "escalation_rate",
    label: "Escalation rate",
    unit: "pct",
    higher_is_better: false,
    lenses: ALL_LENSES,
    value: (f) => rateOf(f, (o) => o.escalated),
  },
  {
    id: "error_share",
    label: "Hit an error",
    unit: "pct",
    higher_is_better: false,
    lenses: ALL_LENSES,
    value: (f) => f?.error_share ?? null,
  },
  {
    id: "cost_per_session",
    label: "Cost per session",
    unit: "usd",
    higher_is_better: false,
    lenses: ALL_LENSES,
    value: (f) => f?.cost?.per_session ?? null,
  },
  {
    id: "latency_p50",
    label: "Latency p50",
    unit: "ms",
    higher_is_better: false,
    lenses: ALL_LENSES,
    value: (f) => f?.latency?.p50 ?? null,
  },
  {
    id: "latency_p95",
    label: "Latency p95",
    unit: "ms",
    higher_is_better: false,
    lenses: ALL_LENSES,
    value: (f) => f?.latency?.p95 ?? null,
  },
  {
    id: "sentiment",
    label: "Sentiment",
    unit: "score",
    higher_is_better: true,
    lenses: ALL_LENSES,
    hint: "Average user sentiment, 1 (very negative) to 5 (very positive).",
    // To two places, as the report keeps it, so a change is not rounding.
    value: (f) =>
      f?.sentiment?.avg == null
        ? null
        : Math.round(f.sentiment.avg * 100) / 100,
  },
  {
    id: "negative_share",
    label: "Felt negative",
    unit: "pct",
    higher_is_better: false,
    lenses: ["feel"],
    value: (f) =>
      f?.sentiment?.rated ? f.sentiment.negative / f.sentiment.rated : null,
  },
];

const DEFAULTS = { short: "ended_badly" };
const FALLBACK = "resolution_rate";

const ATTRIBUTE_PREFIX = "attr:";

const humanise = (key) => {
  const text = String(key).replace(/_/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
};

/**
 * A report's own attributes as measures: yes/no ones as a rate, numbers as
 * a mean. Text attributes have no single value and are left out. Whether
 * more is better is the report's call, so it stays unknown (null).
 */
export function attributeMeasures(run) {
  return (run?.settings?.attributes ?? [])
    .filter((a) => a?.key && (a.type === "boolean" || a.type === "number"))
    .map((a) => ({
      id: `${ATTRIBUTE_PREFIX}${a.key}`,
      label: humanise(a.key),
      unit: a.type === "boolean" ? "pct" : "number",
      higher_is_better: null,
      lenses: ALL_LENSES,
      hint: a.description || undefined,
      value: (f) => {
        const stat = f?.attributes?.[a.key];
        return (a.type === "boolean" ? stat?.rate : stat?.mean) ?? null;
      },
    }));
}

/** The measures a lens offers: the built-in ones, then the report's own. */
export const measuresFor = (lensId, run) =>
  [...MEASURES, ...attributeMeasures(run)].filter((m) =>
    m.lenses.includes(lensId),
  );

export const defaultMeasureId = (lensId) => DEFAULTS[lensId] ?? FALLBACK;

/** A measure by id for a lens, else the lens default, else Resolution rate. */
export function measureFor(lensId, measureId, run) {
  const options = measuresFor(lensId, run);
  return (
    options.find((m) => m.id === measureId) ??
    options.find((m) => m.id === defaultMeasureId(lensId)) ??
    MEASURES.find((m) => m.id === FALLBACK)
  );
}

/**
 * Whether the server tested a change against chance, as it does a rate's
 * only: a topic's reading says so by its `q`, null for money, time and a
 * score, and for every measure of a saved report, which tests none; one
 * without the field (a metric of the topic's page, a card) by its unit. Only
 * a tested change takes a colour: another is grey, with its arrow, however
 * large it is.
 */
export const isTested = (reading, unit) =>
  reading?.q === undefined ? unit === "pct" : reading.q !== null;
/** What the tooltip of a change that nothing tested says. */
export const UNTESTED_CHANGE = "Not tested, so it may be chance";

/** The measure as the overview payload carries it. */
export const measureHeader = (measure) => ({
  id: measure.id,
  label: measure.label,
  unit: measure.unit,
  higher_is_better: measure.higher_is_better,
});
