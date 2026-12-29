// Answers of the server for the Annotation scores page, as small as they can
// be and whole: what each test changes is passed in.

export const LABELS = [
  { id: "a", name: "helpfulness", type: "numeric" },
  { id: "b", name: "accuracy", type: "numeric" },
  { id: "t", name: "Helpful", type: "thumbs_up_down" },
  { id: "s", name: "Quality", type: "star" },
  { id: "c", name: "Verdict", type: "categorical" },
  { id: "w", name: "Why", type: "text" },
];
export const label = (id) => LABELS.find((item) => item.id === id);

export const WINDOW = {
  start: "2026-11-01T00:00:00Z",
  end: "2026-12-01T00:00:00Z",
};
export const BEFORE = {
  start: "2026-10-02T00:00:00Z",
  end: "2026-11-01T00:00:00Z",
};
export const items = (traces = 0, spans = 0, sessions = 0) => ({
  traces,
  spans,
  sessions,
});

const noReviewers = {
  n: 0,
  items: items(),
  min_overlap: 5,
  agreed: 0,
  expected: null,
  alpha: null,
  beyond_chance: false,
  typical_gap: null,
  random_gap: null,
  differ: 0,
  differences: [],
};

const day = (date, rest) => ({
  date,
  mean: null,
  ratios: [],
  unusual: false,
  start: `${date}T00:00:00Z`,
  end: new Date(Date.parse(`${date}T00:00:00Z`) + 86400000).toISOString(),
  ...rest,
});

/** One thumbs score: 3 up and 1 down, on 4 traces. */
export function thumbsReport({ details, distribution, ...rest } = {}) {
  return {
    labels: LABELS,
    labels_truncated: false,
    window: WINDOW,
    trend_step: "day",
    counted_from: null,
    agreement: null,
    distribution: {
      label: label("t"),
      kind: "categorical",
      n: 4,
      mean: null,
      min: null,
      max: null,
      buckets: [],
      bucket_items: [],
      categories: [
        { value: "up", count: 3 },
        { value: "down", count: 1 },
      ],
      category_items: [items(3), items(1)],
      categories_truncated: false,
      ...distribution,
    },
    trend: [
      day("2026-11-03", {
        n: 3,
        ratios: [
          { value: "up", ratio: 1 },
          { value: "down", ratio: 0 },
        ],
        items: items(3),
      }),
      day("2026-11-05", {
        n: 1,
        ratios: [
          { value: "up", ratio: 0 },
          { value: "down", ratio: 1 },
        ],
        items: items(1),
      }),
    ],
    details: {
      headline: { value: 0.75, category: "up" },
      scale: { min: null, max: null },
      items: items(4),
      before: { n: 10, value: 0.7 },
      before_window: BEFORE,
      before_too_many: false,
      change: { delta: 0.05, clear: false, better: null },
      people: [
        {
          score_source: "human",
          annotator_id: "asha",
          name: "Asha Rao",
          n: 3,
          value: 1,
          items: items(3),
          last_at: "2026-11-05T10:00:00Z",
        },
        {
          score_source: "end_user",
          annotator_id: null,
          name: null,
          n: 1,
          value: 0,
          items: items(1),
          last_at: "2026-11-03T10:00:00Z",
        },
      ],
      people_total: 2,
      given_by: [
        {
          score_source: "human",
          annotator_id: "asha",
          name: "Asha Rao",
          n: 3,
        },
        { score_source: "end_user", annotator_id: null, name: null, n: 1 },
      ],
      reviewers: noReviewers,
      end_users: null,
      said_most: [],
      written: [],
      written_total: details?.written?.length ?? 0,
      compare_with: [],
      items_from: "2026-10-20T08:00:00Z",
      last_at: null,
      ...details,
    },
    ...rest,
  };
}

/** One star score of `counts`, one star first. */
export function starReport(counts, { details, ...rest } = {}) {
  const n = counts.reduce((sum, count) => sum + count, 0);
  const mean = n
    ? counts.reduce((sum, count, index) => sum + count * (index + 1), 0) / n
    : null;
  return thumbsReport({
    distribution: {
      label: label("s"),
      kind: "numeric",
      n,
      mean,
      min: 1,
      max: 5,
      buckets: counts.map((count, index) => ({
        lower: index + 1,
        upper: index + 1,
        count,
      })),
      bucket_items: counts.map((count) => items(count)),
      categories: [],
      category_items: [],
    },
    trend: [day("2026-11-03", { n, mean, items: items(n) })],
    details: {
      headline: { value: mean, category: null },
      scale: { min: 1, max: 5 },
      items: items(n),
      ...details,
    },
    ...rest,
  });
}

/** A row of the list of all scores. */
export const overviewRow = (id, rest) => ({
  label: label(id),
  kind: "categorical",
  n: 10,
  headline: { value: null, category: null },
  said_most: null,
  scale: { min: null, max: null },
  spread: [],
  before: null,
  change: null,
  people: 0,
  differ: 0,
  tied: 0,
  sources: [{ score_source: "api", n: 10 }],
  last_at: "2026-11-05T10:00:00Z",
  ...rest,
});

export const overview = (scores, rest) => ({
  window: WINDOW,
  before_window: BEFORE,
  labels_truncated: false,
  n: scores.reduce((sum, row) => sum + row.n, 0),
  items: items(9, 2, 1),
  people: 2,
  sources: [
    { score_source: "human", n: 8 },
    { score_source: "end_user", n: 4 },
  ],
  given_by: [
    { score_source: "human", annotator_id: "asha", name: "Asha Rao", n: 5 },
    { score_source: "human", annotator_id: "ben", name: "Ben Ortiz", n: 3 },
    { score_source: "end_user", annotator_id: null, name: null, n: 4 },
  ],
  counted_from: null,
  before_counted: true,
  scores,
  unscored: [],
  last_at: null,
  ...rest,
});
