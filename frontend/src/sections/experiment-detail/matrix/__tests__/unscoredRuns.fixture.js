// R3 `shape=matrix` (pass_at_1) of an endpoint experiment run twice, as the
// server stored it: two Pass/fail evaluations, `Judge` (shown first) and
// `Short answer`. In #12, #11 and #10 both scored every row. In #5, #4 and #3
// the judge gave no score on any row (the plan's evaluations a minute were
// used up), and in #3 `Short answer` has none on rows 2 and 3 either. A try
// whose evaluations are not all in, with none failed, has no outcome (null).
export const JUDGE = "bfe74e66-daca-4987-b032-f7ae08fd2f24";
export const SHORT = "e848ce48-b7f1-4c0e-9f0a-3c1d2b4a5e6f";

export const PLAIN = "6f4faf83-f001-53b0-9c1d-043f770df608"; // #12, baseline
export const POLITE = "0f8a9b60-55cb-5966-916c-b17f8a4159f0"; // #11
export const LOUD = "06a074e5-8081-51b2-8478-ab296a642392"; // #10
export const PLAIN_OLD = "c37dcbef-6da3-5879-a119-423b5a4b24b9"; // #5
export const POLITE_OLD = "15aac4e6-d0ca-5f47-9d98-96d45473e61e"; // #4
export const LOUD_OLD = "5648f858-b918-52d6-a055-1ff857dea834"; // #3

export const cell = (judge, short) => {
  const scores = { [JUDGE]: judge, [SHORT]: short };
  const keysOf = (v) => Object.keys(scores).filter((k) => scores[k] === v);
  const known = Object.values(scores);
  return {
    trials: [known.includes(0) ? false : known.includes(null) ? null : true],
    trial_numbers: [1],
    result_ids: ["result"],
    cost_usd: [null],
    wall_ms: [140],
    trace_ids: [null],
    trace_summary: [{ status: "completed", trial_number: 1, carried: false }],
    failed_evals: [keysOf(0)],
    passed_evals: [keysOf(1)],
    carried: [false],
    scores: Object.fromEntries(
      Object.entries(scores).map(([k, value]) => [
        k,
        value == null
          ? { value: null, status: "not_assessed", n: 0 }
          : { value, status: "assessed", n: 1 },
      ]),
    ),
  };
};

// [Judge, Short answer] of rows 1 to 4.
const STORED = {
  [PLAIN]: [
    [1, 1],
    [1, 1],
    [1, 0],
    [1, 1],
  ],
  [POLITE]: [
    [1, 0],
    [1, 0],
    [1, 0],
    [1, 0],
  ],
  [LOUD]: [
    [1, 1],
    [1, 1],
    [1, 0],
    [1, 1],
  ],
  [PLAIN_OLD]: [
    [null, 1],
    [null, 1],
    [null, 0],
    [null, 1],
  ],
  [POLITE_OLD]: [
    [null, 0],
    [null, 0],
    [null, 0],
    [null, 0],
  ],
  [LOUD_OLD]: [
    [null, 1],
    [null, null],
    [null, null],
    [null, 1],
  ],
};

const NAMES = {
  [PLAIN]: ["#12", "Plain bot"],
  [POLITE]: ["#11", "Polite bot"],
  [LOUD]: ["#10", "Loud bot"],
  [PLAIN_OLD]: ["#5", "Plain bot"],
  [POLITE_OLD]: ["#4", "Polite bot"],
  [LOUD_OLD]: ["#3", "Loud bot"],
};

export const RUN_IDS = Object.keys(NAMES);

export const RUNS = RUN_IDS.map((run_id) => ({
  run_id,
  label: NAMES[run_id][0],
  name: NAMES[run_id][1],
  status: "completed",
  experiment_id: "exp-1",
  comparison_group: "g",
  progress: { status: "Completed", total: 4, done: 4 },
}));

export const metric = (key, name) => ({
  key,
  name,
  kind: "eval",
  output_type: "pass_fail",
  higher_is_better: true,
});

/** The stored matrix; `stored` replaces the scores of some runs. */
export const matrixOf = (stored = {}, { runs = RUNS } = {}) => {
  const data = { ...STORED, ...stored };
  return {
    total: 4,
    rows: ["north", "south", "a very long region name", "east"].map(
      (input, i) => ({
        row_id: `row-${i + 1}`,
        label: String(i + 1),
        values: { input },
        source: null,
        cells: Object.fromEntries(
          RUN_IDS.map((id) => [id, cell(...data[id][i])]),
        ),
      }),
    ),
    columns: Object.fromEntries(
      RUN_IDS.map((id) => [
        id,
        {
          trials: 1,
          status: "completed",
          trial_count_source: "immutable_plan",
          pass_fail_evals: 2,
        },
      ]),
    ),
    summary: {
      runs,
      metrics: [metric(JUDGE, "Judge"), metric(SHORT, "Short answer")],
    },
  };
};
