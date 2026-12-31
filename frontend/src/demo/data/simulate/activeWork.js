/* Proposed: GET /simulate/api/active-work/. Lists the same runs, epochs and
   builds the other pages show, so the side menu always agrees with them. */
import { on } from "../../router";
import { advanceBuilds } from "../world/builds";
import { ENVIRONMENTS, store } from "../world/environments";
import { EPOCHS, advanceEpoch } from "../world/epochs";
import { callsOf, countOutcomes } from "../world/results";
import { runResults } from "./shared";

// How many of the latest ended runs and epochs are listed.
const RECENT = 5;

const item = (env, kind, spec) => ({
  kind,
  state: "running",
  environment_id: env.id,
  environment_name: env.name,
  run_test_id: null,
  finished_at: null,
  done: null,
  total: null,
  pass_rate: null,
  ...spec,
});

const runItem = (env, run) => {
  const calls = callsOf(env, run);
  const { queued, in_progress: live, cancelled } = countOutcomes(calls);
  const rate = run.state === "completed" ? runResults(env, run).passRate : null;
  return item(env, "run", {
    id: run.id,
    name: `Run ${run.n}`,
    state: { running: "running", failed: "failed" }[run.state] ?? "finished",
    run_test_id: env.runTestId,
    started_at: run.startedAt,
    finished_at: run.completedAt,
    done: calls.length - queued - live - cancelled,
    total: calls.length,
    pass_rate: rate ?? null,
  });
};

const activeWork = () => {
  EPOCHS.forEach(advanceEpoch);
  advanceBuilds();
  const items = [
    ...ENVIRONMENTS.flatMap((env) => env.runs.map((run) => runItem(env, run))),
    ...EPOCHS.map((one) =>
      item(store, "fix", {
        id: one.id,
        name: `Epoch ${one.n}`,
        state: one.state === "running" ? "running" : "finished",
        started_at: one.startedAt,
        finished_at: one.finishedAt,
      }),
    ),
    ...ENVIRONMENTS.filter(
      (env) => env.status === "building" || env.status === "needs_input",
    ).map((env) =>
      item(env, "build", {
        id: env.id,
        name: env.name,
        state: env.status === "building" ? "running" : "waiting",
        started_at: env.updatedAt,
      }),
    ),
  ];
  const active = items
    .filter((one) => !one.finished_at)
    .sort((a, b) => b.started_at.localeCompare(a.started_at));
  const ended = items
    .filter((one) => one.finished_at)
    .sort((a, b) => b.finished_at.localeCompare(a.finished_at));
  return { items: [...active, ...ended.slice(0, RECENT)] };
};

export const activeWorkRoutes = [
  on("get /simulate/api/active-work/", activeWork),
];
