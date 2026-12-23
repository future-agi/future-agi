/*
  The ways a trainer can come in on an RL environment, and which of them an
  environment can use (backend: whole_agent over ORS, train_my_model through a
  hosted run).

  My agent runs on my side (whole_agent): the trainer's own agent plays each task over
  ORS. The backend refuses a task with simulated actors or an opening event,
  because a bare ORS client has no way to answer them.
  Future AGI runs my agent, I host the model (train_my_model): only an agent we
  host from source, whose model calls we can relay to the trainer's endpoint.
*/
import { definitionOf } from "./agentRegistry";
import { callerCastOf, subActorsOf } from "./subActors";

/* `short` is the chip; `label` is the full line where there's room. */
export const RL_DRIVES = [
  {
    id: "whole_agent",
    short: "My agent",
    label: "My agent runs on my side",
    way: "agent",
  },
  {
    id: "train_my_model",
    short: "My model",
    label: "Future AGI runs my agent, I host the model",
    way: "model",
  },
];

export const NEEDS_HOSTED_AGENT = "Needs an agent we host from source";

/* The agent records of this environment, if it has one. */
const agentOf = (envState) => envState?.agent || null;

/** Is the environment's agent one we host from source (a repository or an upload)? */
export const agentHostedFromSource = (envState) => {
  const agent = agentOf(envState);
  if (!agent) return false;
  const def = definitionOf(agent);
  return (
    def.kind === "repo" ||
    def.kind === "upload" ||
    (def.kind === "framework" && !!def.repoUrl)
  );
};

/**
 * How many of the train tasks the trainer's own agent can play over ORS:
 * a task with simulated actors (sub-actors) is refused. Scenarios carry no
 * opening-event field, so only actors count here.
 * { total, runnable, refused }
 */
export const driveFitOf = (env, envState) => {
  const trainIds = envState?.lockedRelease?.splits?.train || [];
  const rows = envState?.scenarios || [];
  const callers = callerCastOf(env, envState);
  const refused = trainIds.filter((id) => {
    const row = rows.find((r) => r.id === id);
    return row && subActorsOf(row, callers, env).length > 0;
  }).length;
  return {
    total: trainIds.length,
    runnable: trainIds.length - refused,
    refused,
  };
};

/**
 * Each way in with whether this environment can use it:
 * [{ id, label, way, enabled, reason }]. `reason` is one short line, only
 * when the way is disabled.
 */
export const rlWaysOf = (env, envState) => {
  const fit = driveFitOf(env, envState);
  return RL_DRIVES.map((d) => {
    if (d.id === "train_my_model")
      return agentHostedFromSource(envState)
        ? { ...d, enabled: true, reason: null }
        : { ...d, enabled: false, reason: NEEDS_HOSTED_AGENT };
    return fit.total > 0 && fit.runnable === 0
      ? { ...d, enabled: false, reason: "Every task has simulated actors" }
      : { ...d, enabled: true, reason: null };
  });
};

/** The way to start on: the first one this environment can use. */
export const firstWayOf = (ways) => (ways.find((w) => w.enabled) || ways[0]).id;

/** Train tasks a way in can run: "My agent" skips tasks with simulated actors. */
export const trainableTasksOf = (env, envState, drive) => {
  const fit = driveFitOf(env, envState);
  return drive === "whole_agent" && fit.refused > 0 ? fit.runnable : fit.total;
};

/**
 * The train scenarios the trainer's own agent can't play over ORS, with why
 * (dev's support/ unserved_scenarios): [{ scenario, reason }].
 */
export const unservedScenariosOf = (env, envState) => {
  const trainIds = envState?.lockedRelease?.splits?.train || [];
  const rows = envState?.scenarios || [];
  const callers = callerCastOf(env, envState);
  return trainIds
    .map((id) => rows.find((r) => r.id === id))
    .filter((row) => row && subActorsOf(row, callers, env).length > 0)
    .map((row) => ({
      scenario: row.title || row.name || row.id,
      reason: "has simulated actors",
    }));
};
