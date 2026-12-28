/* Ready to run: every check passed, for the scenarios picked. */
import { nowIso } from "../../ids";
import { on } from "../../router";
import { membersOf } from "../world/members";
import { defaultsOf, numberOf, pin, withEnv } from "./shared";

const CHECKS = [
  ["pair_check", "Versions work together"],
  ["start_and_message", "Starts and replies"],
  ["tool_binding", "Tools wired to the test world"],
  ["reset", "World resets"],
  ["evidence", "Evidence the checks need"],
];
const NONE = { count: 0, keys: [], truncated: false };
const EMPTY = { keys: [], truncated: false };

const readiness = withEnv((env, { query, body }) => {
  const now = defaultsOf(env);
  const asked = { ...query, ...body };
  const pick = (piece) =>
    numberOf(env, piece, asked[`${piece}_version_id`], now[piece]);
  const suite = membersOf(env, pick("suite")).map((one) => one.key);
  const chosen = suite.filter(
    (key) =>
      (!asked.scenario_ids || asked.scenario_ids.includes(key)) &&
      !asked.exclude_scenario_ids?.includes(key),
  );
  const left = suite.filter((key) => !chosen.includes(key));
  return {
    pairing: {
      agent_version: pin(env, "agent", pick("agent")),
      environment_version: pin(env, "environment", pick("environment")),
      suite_version: pin(env, "suite", pick("suite")),
      evidence: "pair_certificate",
      agent_tools: { read: true, count: env.tools.length },
      evidence_unreadable: false,
    },
    validation: {
      state: "ready",
      job_id: null,
      purpose: null,
      finished_at: env.updatedAt,
      error: null,
    },
    answer: { kind: "ready", worst: "supported", reason_code: null },
    areas: CHECKS.map(([id]) => ({ id, status: "supported", rows: [id] })),
    rows: CHECKS.map(([id, label]) => ({
      id,
      label,
      area: id,
      status: "supported",
      measured: true,
      finding: "passed",
      reason_code: null,
      reason: null,
      targets: [],
      blocked_by: null,
      stale_because: null,
      was: null,
      evidence: [],
      checked_at: env.updatedAt,
      fix: null,
      consequence: "",
      needed_by: chosen.length,
      affected: { count: 0, of: chosen.length, keys: [], truncated: false },
    })),
    workers: [],
    counts: {
      supported: CHECKS.length,
      partial: 0,
      blocked: 0,
      unavailable: 0,
      untested: 0,
      stale: 0,
    },
    blockers: 0,
    catalog_version: "1",
    rules_version: "1",
    computed_at: nowIso(),
    selection: {
      suite_total: suite.length,
      excluded: {
        count: left.length,
        keys: left,
        truncated: false,
        reason: "not_selected",
      },
      changed: { ...NONE, since: null },
      requested: chosen.length,
      eligible: chosen.length,
      blocked: 0,
      stale: 0,
      untested: 0,
      lists: {
        eligible: { keys: chosen, truncated: false },
        blocked: EMPTY,
        stale: EMPTY,
        untested: EMPTY,
      },
      held_by: [],
      blocking_area: null,
      dropped: [],
      grading: {
        gradable: chosen.length,
        not_gradable: [],
        truncated: false,
      },
      requirements_recorded: true,
      next: null,
      running: chosen.length,
      held_back: { ...NONE, names: {}, by: {} },
      reasons: {},
    },
  };
});

const PATH = "/simulate/api/harness-environments/{id}/capabilities/";
export const readinessRoutes = [
  on(`get ${PATH}`, readiness),
  on(`post ${PATH}`, readiness),
];
