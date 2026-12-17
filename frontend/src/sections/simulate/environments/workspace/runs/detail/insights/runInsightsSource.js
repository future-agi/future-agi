/*
  What a run report reads. The server reads every finished call of the run,
  never a sample and never a pick of them, so the page sends no unit, sample
  size or list of calls. An analysed unit is one call and its `unit_id` is the
  call execution id: a citation, a category's trials, Debug and Improve open
  the run's own calls by it.
*/
export const RUN_UNIT = "calls";

// The most calls a report reads; the server refuses a larger run.
export const MAX_REPORT_CALLS = 500;
