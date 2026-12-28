/* Proposed: GET /simulate/api/active-work/. Counts the same runs, epochs and
   builds the other pages show, so the side menu always agrees with them. */
import { on } from "../../router";
import { advanceBuilds } from "../world/builds";
import { ENVIRONMENTS, store } from "../world/environments";
import { EPOCHS, advanceEpoch } from "../world/epochs";

const item = (env, kind, spec) => ({
  kind,
  state: "running",
  environment_id: env.id,
  environment_name: env.name,
  run_test_id: null,
  ...spec,
});

const activeWork = () => {
  EPOCHS.forEach(advanceEpoch);
  advanceBuilds();
  const items = [
    ...ENVIRONMENTS.flatMap((env) =>
      env.runs
        .filter((run) => run.state === "running")
        .map((run) =>
          item(env, "run", {
            id: run.id,
            name: `Run ${run.n}`,
            run_test_id: env.runTestId,
            started_at: run.startedAt,
          }),
        ),
    ),
    ...EPOCHS.filter((one) => one.state === "running").map((one) =>
      item(store, "fix", {
        id: one.id,
        name: `Epoch ${one.n}`,
        started_at: one.startedAt,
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
  return {
    items: items.sort((a, b) => b.started_at.localeCompare(a.started_at)),
  };
};

export const activeWorkRoutes = [
  on("get /simulate/api/active-work/", activeWork),
];
