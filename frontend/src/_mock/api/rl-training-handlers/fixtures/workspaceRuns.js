import { runsFixture } from "./runs";

// workspace/runs/ in the real shape (rl_ui_runs.list_workspace_runs, PR #9709): a row per
// run, newest first across environments, and a row with run null for an environment with
// none (active_lock null too when it was never locked). Each row here comes with the date
// the backend sorts it by; the handler adds the local environment's rows from its runs/.
const LONG_ENV =
  "Airline rebooking assistant for delayed international connections and partner fares";

const daysAgo = (days) =>
  new Date(Date.now() - days * 86_400_000).toISOString();

// The local environment whose rows the handler builds from its lock history and runs/.
export const LOCAL_ENV = {
  environment_id: "823adfb3-9dad-4b38-ace9-12c8ce25825b",
  environment_name: "Airline Rebooking Assistant",
};
// Its creation, the date of its row when it was never locked.
export const LOCAL_ENV_CREATED = daysAgo(40);

const lockRef = (index, label, lockedAt) => ({
  id: `7c3a5e10-2d4f-4b6a-9c8e-${String(index).padStart(12, "0")}`,
  label,
  locked_at: lockedAt,
  unlocked_at: null,
});

const runOn = (run, lock) => ({
  ...run,
  lock,
  held_out: run.held_out && { ...run.held_out, lock: lock.id },
});

const REFUND_LOCK = lockRef(2, "2026.11.3", daysAgo(3));

export const workspaceRunsFixture = {
  full: [
    [
      REFUND_LOCK.locked_at,
      {
        // a real local chat environment, so its setup link lands
        environment_id: "b5c10b34-1988-41fb-88e5-b89f2a2b9453",
        environment_name: "Refund Desk",
        active_lock: REFUND_LOCK,
        run: null,
      },
    ],
    [
      daysAgo(5),
      {
        environment_id: "c8d0e2f4-6a81-4b3c-9d5e-7f9a1b3c5d7e",
        environment_name: "Loyalty Points Helper",
        active_lock: null,
        run: null,
      },
    ],
  ],
  // Twelve environments, half with six runs each: more rows than one page.
  long: Array.from({ length: 12 }, (_, index) => {
    const env = {
      environment_id: `d9e1f3a5-7b92-4c4d-8e6f-${String(index).padStart(12, "0")}`,
      environment_name: `${LONG_ENV} ${index + 1}`,
      active_lock:
        index % 2 ? null : lockRef(10 + index, `${LONG_ENV} v12`, daysAgo(400)),
    };
    return index % 2
      ? [[daysAgo(400 + index), { ...env, run: null }]]
      : runsFixture.long.results.map((run) => [
          run.started_at,
          { ...env, run: runOn(run, env.active_lock) },
        ]);
  }).flat(),
  empty: [],
};
