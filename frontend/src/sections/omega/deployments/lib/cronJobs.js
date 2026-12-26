// What a cron job says about the access token its calls need. Without a public
// domain the server holds no token for an agent, so a job names the secret of
// the workspace that has it (EE project-deployments/cron/token.ts). Only names
// are handled here, never a value.
import { isCustomerSafe } from "src/sections/omega/shared/customerSafe";

/**
 * EE's own words on a job or a run, or null. EE's Console calls a secret a
 * credential and keeps them under Credentials. An upper-case name in them is a
 * secret that the customer named.
 */
export const serverSays = (text) =>
  isCustomerSafe(text, { names: true })
    ? text
        .trim()
        .replace(/\bunder Credentials\b/g, "under Secrets")
        .replace(/\bcredential\b/g, "secret")
    : null;

/** Whether this server lets a job name a secret; unknown while it has no job. */
export const canNameSecret = (deployment, jobs) =>
  // Behind a public address the server has a token of its own.
  deployment?.urlReach !== "network" &&
  (!jobs?.length || jobs.some((job) => job.accessTokenSecret !== undefined));

/**
 * Whether a secret can be chosen for this job: it has one, or EE asks for one.
 * Not for a path that never gets the token, where none would help.
 */
export const takesSecret = (job) =>
  Boolean(job.accessTokenSecret) || /name the credential/.test(job.note ?? "");

/** A run in one line. One that was skipped or cut off took no time. */
export const runLine = (run) =>
  [
    run.startedAt,
    run.trigger,
    `${run.status}${run.httpStatus ? ` (HTTP ${run.httpStatus})` : ""}${run.skippedCount > 1 ? `, ${run.skippedCount} times` : ""}`,
    ...(Number.isFinite(run.durationMs) ? [`${run.durationMs}ms`] : []),
  ].join(" · ");
