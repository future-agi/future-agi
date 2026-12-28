/* Environments started while the demo is open. A build moves through its steps
   on a timer, then the environment is ready with its first versions. */
import { SECOND, newId, nowIso } from "../../ids";
import { ENVIRONMENTS, newBuild, readyBuild } from "./environments";

export const BUILD_STAGES = [
  "understanding_agent",
  "generating_environment",
  "generating_data",
  "generating_scenarios",
  "validating_scenarios",
];
const STAGE_MS = 5 * SECOND;

/** Starts a build and puts its environment first in the list. */
export const startBuild = (spec) => {
  const env = newBuild(`built-${newId("build")}`, {
    ...spec,
    stage: BUILD_STAGES[0],
    createdAt: nowIso(),
    updatedAt: nowIso(),
  });
  ENVIRONMENTS.unshift(env);
  return env;
};

/** Moves every build started here to where it should be by now. */
export const advanceBuilds = () =>
  ENVIRONMENTS.filter((env) => env.timed && env.status === "building").forEach(
    (env) => {
      const at = Math.floor(
        (Date.now() - Date.parse(env.createdAt)) / STAGE_MS,
      );
      if (at >= BUILD_STAGES.length) {
        readyBuild(env);
      } else if (BUILD_STAGES[at] !== env.stage) {
        env.stage = BUILD_STAGES[at];
        env.updatedAt = nowIso();
      }
    },
  );
