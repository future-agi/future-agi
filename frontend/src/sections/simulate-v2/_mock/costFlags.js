/*
  Cost before and during a simulation run (plan T34).
    SHOW_RUN_ESTIMATE — the estimate, its assumptions and breakdown in the
                        Run simulation dialog.
    SHOW_RUN_CAP      — "Stop at", "Warn me at", the cap passed to the run,
                        its enforcement while it plays, and the limit-reached
                        bar with "Raise limit and continue".
  The run's Cost tab (what it did cost) is always on.
*/
export const SHOW_RUN_ESTIMATE = true;
export const SHOW_RUN_CAP = false;

/*
  Cost before an Epoch starts (Kartik, 25 Nov): an estimate and a warning
  when the budget is below it. Built in the prototype and on, but Later for
  engineering — not picked up now. Runs use the two flags above.
*/
export const SHOW_EPOCH_COST = true;
