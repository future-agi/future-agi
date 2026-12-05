import { useState } from "react";

import { commandsFor, type CliValues } from "./rlCli";
import type { RlStageId } from "./rlTraining.constants";

export type DoIn = "app" | "terminal";

const DO_IN_KEY = "rl-do-in";

/*
  The App / Terminal choice for in-app steps, remembered for the browser
  session. Terminal steps (6 and 7) have no switch: their own content is the
  terminal guide, with the commands inline. A browser without session storage
  starts on App.
*/
function readDoIn(): DoIn {
  try {
    return window.sessionStorage?.getItem(DO_IN_KEY) === "terminal" ? "terminal" : "app";
  } catch {
    return "app";
  }
}
function writeDoIn(v: DoIn) {
  try {
    window.sessionStorage?.setItem(DO_IN_KEY, v);
  } catch {
    // Nothing to remember it in.
  }
}

export function useDoIn(): [DoIn, (v: DoIn) => void] {
  const [value, setValue] = useState<DoIn>(readDoIn);
  const set = (v: DoIn) => {
    writeDoIn(v);
    setValue(v);
  };
  return [value, set];
}

export function hasCommands(stage: RlStageId, values: CliValues | null | undefined) {
  return Boolean(values && commandsFor(stage, values).length);
}
