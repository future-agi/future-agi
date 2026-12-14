import { HttpResponse, http } from "msw";
import { HOST_API } from "src/config-global";
import { answer, pick, rlMode } from "./stub";
import { lockHistory, lockOf, lockRef } from "./standIns";
import { runDetail, runsFixture } from "./fixtures/runs";
import {
  LOCAL_ENV,
  LOCAL_ENV_CREATED,
  workspaceRunsFixture,
} from "./fixtures/workspaceRuns";
import {
  attemptDetail,
  attemptLog,
  attemptsFixture,
  passRulesFixture,
  runLogsFixture,
  scenariosFixture,
} from "./fixtures/runParts";
import { compareBody, supportFixture } from "./fixtures/support";

// The real rl-ui routes (simulate/views/rl_ui.py), answered in their real shapes
// because the local backend has none.

const RL_UI = `${HOST_API}/simulate/api/rl-ui`;

const query = (request) => new URL(request.url).searchParams;

// page and page_size as the backend reads them (page_size defaults to 50).
const paged = (request, rows) => {
  const params = query(request);
  const page = Math.max(1, Number(params.get("page")) || 1);
  const size = Math.min(
    200,
    Math.max(1, Number(params.get("page_size")) || 50),
  );
  return {
    count: rows.length,
    page,
    page_size: size,
    results: rows.slice((page - 1) * size, page * size),
  };
};

// HostedHarnessError.as_dict: the code, the sentence, whether a retry can help.
const refuse = (status, error, message) =>
  HttpResponse.json({ error, message, retryable: false }, { status });

const read = (path, name, fixture) =>
  http.get(`${RL_UI}/:envId/${path}`, () =>
    answer(name, (mode) => pick(fixture, mode)),
  );

// Each run trained on the newest lock; in full, the two oldest on the lock before it when
// there is one, so runs/?lock= has something to tell apart; in long, twelve more there, so
// that lock's runs page. A run needs a lock: none, no runs.
const runsOf = (envId, mode) => {
  const [latest, previous] = lockHistory(envId);
  if (!latest) return [];
  const current = pick(runsFixture, mode).results;
  const older = mode === "long" && previous ? runsFixture.longEarlier : [];
  const rows = [...current, ...older];
  return rows.map((row, index) => {
    const lock =
      previous &&
      ((mode === "full" && index >= rows.length - 2) || index >= current.length)
        ? previous
        : latest;
    return {
      ...row,
      lock: lockRef(lock),
      held_out: row.held_out && { ...row.held_out, lock: lock.id },
    };
  });
};
const findRun = (envId, mode, ref) =>
  runsOf(envId, mode).find((run) => run.run_ref === ref) ??
  runsOf(envId, "full").find((run) => run.run_ref === ref);

// The local environment's group comes from the same lock history and runs as its runs/,
// so the RL training page names the same lock the drawer, Training runs and the run view
// do. Rows go newest first across environments: a run by started_at, an environment with
// none by its latest lock, else its creation.
const localGroup = (mode) => {
  const envId = LOCAL_ENV.environment_id;
  const active = lockOf(envId);
  const [latest] = lockHistory(envId);
  const shown = { ...LOCAL_ENV, active_lock: active ? lockRef(active) : null };
  // In full, the runs the runs/ handler's mode gives, so the RL training page and Training runs list the same.
  const rows = runsOf(envId, mode === "full" ? rlMode("runs") : mode);
  if (rows.length)
    return rows.map((run) => [run.started_at, { ...shown, run }]);
  return [[latest?.lockedAt ?? LOCAL_ENV_CREATED, { ...shown, run: null }]];
};

// Before :envId/runs/, which would read "workspace" as an environment id.
const workspaceRuns = http.get(`${RL_UI}/workspace/runs/`, ({ request }) =>
  answer("workspaceRuns", (mode) => {
    const dated = [
      ...(mode === "empty" ? [] : localGroup(mode)),
      ...pick(workspaceRunsFixture, mode),
    ].sort(([a], [b]) => b.localeCompare(a));
    return paged(
      request,
      dated.map(([, row]) => row),
    );
  }),
);

// Every lock the environment has had, newest first, each with whether the environment has
// moved on from it (a lock unlocked here keeps the current versions: not stale).
const locks = http.get(`${RL_UI}/:envId/locks/`, ({ params }) =>
  answer("locks", (mode) => ({
    results:
      mode === "empty"
        ? []
        : lockHistory(params.envId).map((one) => ({
            ...lockRef(one),
            stale: Boolean(one.stale),
            changed_at: one.changedAt ?? null,
          })),
  })),
);

// The stand-in's lock: support/ says not locked without one.
const support = http.get(`${RL_UI}/:envId/support/`, ({ params }) =>
  answer("support", (mode) => {
    const lock = lockOf(params.envId);
    if (!lock) return supportFixture.empty;
    const body = pick(supportFixture, mode);
    return {
      ...body,
      lock: {
        label: lock.label,
        train_tasks: lock.train,
        test_tasks: lock.test,
      },
    };
  }),
);

const isUntagged = (row) => row.kind === "untagged";

// Readable unlocked too; ?lock= keeps the runs played on that lock. The untagged bucket
// heads page 1, and named_count leaves it out.
const runs = http.get(`${RL_UI}/:envId/runs/`, ({ request, params }) =>
  answer("runs", (mode) => {
    const lock = query(request).get("lock");
    if (lock && !lockHistory(params.envId).some((one) => one.id === lock)) {
      return refuse(404, "lock_not_found", "No such lock on this environment.");
    }
    const rows = runsOf(params.envId, mode)
      .filter((row) => !lock || row.lock.id === lock)
      .sort((a, b) => isUntagged(b) - isUntagged(a));
    return {
      ...paged(request, rows),
      named_count: rows.filter((row) => !isUntagged(row)).length,
    };
  }),
);

const run = http.get(`${RL_UI}/:envId/runs/:runRef/`, ({ params }) =>
  answer("run", (mode) => {
    const found = findRun(params.envId, mode, params.runRef);
    return found
      ? runDetail(found)
      : refuse(404, "run_not_found", `No run '${params.runRef}'.`);
  }),
);

const scenarios = http.get(`${RL_UI}/:envId/scenarios/`, ({ request }) =>
  answer("scenarios", (mode) =>
    paged(request, pick(scenariosFixture, mode).results),
  ),
);

// Newest first, as the backend sorts by finished_at.
const runLogs = http.get(`${RL_UI}/:envId/runs/:runRef/logs/`, ({ request }) =>
  answer("runLogs", (mode) =>
    paged(
      request,
      [...pick(runLogsFixture, mode).results].sort((a, b) =>
        (b.finished_at ?? "").localeCompare(a.finished_at ?? ""),
      ),
    ),
  ),
);

// Newest first, as the backend sorts by opened_at.
const attempts = http.get(`${RL_UI}/:envId/attempts/`, ({ request }) =>
  answer("attempts", (mode) => {
    const result = query(request).get("result");
    return paged(
      request,
      pick(attemptsFixture, mode)
        .filter((row) => !result || row.result === result)
        .sort((a, b) => b.opened_at.localeCompare(a.opened_at)),
    );
  }),
);

const attempt = http.get(`${RL_UI}/:envId/attempts/:ref/`, ({ params }) =>
  answer("attempt", (mode) =>
    /^[se]_/.test(params.ref)
      ? attemptDetail(params.ref, mode)
      : refuse(404, "attempt_not_found", "No such attempt."),
  ),
);

const attemptLogRead = http.get(
  `${RL_UI}/:envId/attempts/:ref/log/`,
  ({ params }) =>
    answer(
      "attemptLog",
      (mode) =>
        attemptLog(params.ref, mode) ??
        refuse(404, "log_not_kept", "No log kept for this attempt."),
    ),
);

const compare = http.get(`${RL_UI}/:envId/compare/`, ({ request, params }) =>
  answer("compare", (mode) => {
    const refs = (query(request).get("runs") || "")
      .split(",")
      .map((ref) => ref.trim())
      .filter(Boolean);
    if (refs.length < 2 || refs.length > 5) {
      return refuse(400, "compare_invalid", "Provide 2 to 5 runs to compare.");
    }
    const found = refs.map((ref) => findRun(params.envId, mode, ref));
    const missing = refs.find((_, at) => !found[at]);
    if (missing) return refuse(404, "run_not_found", `No run '${missing}'.`);
    if (new Set(found.map((one) => one.trains)).size > 1) {
      return refuse(
        400,
        "compare_mixed",
        "Cannot compare model runs with agent runs.",
      );
    }
    return compareBody(found, mode);
  }),
);

export const stubs = [
  workspaceRuns,
  locks,
  support,
  runs,
  run,
  runLogs,
  scenarios,
  read("pass-rules/", "passRules", passRulesFixture),
  attempts,
  attempt,
  attemptLogRead,
  compare,
];
