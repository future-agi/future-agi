import { isPrototypeMode } from "src/utils/prototype";
import * as launchSwitch from "src/launch/launchSwitch";

// Prototype builds and launch builds with experimentsBasic ON (the committed
// default) or showUnreleased ON use DSX experiment pages. Explicit
// VITE_EXPERIMENTS_NEW_PAGES=false builds (with showUnreleased off) keep
// classic pages. Selecting DSX readers does not enable prototype mode or mock
// data.
export const EXPERIMENTS_BASIC_ENV_KEY = "VITE_EXPERIMENTS_NEW_PAGES";

export const experimentsBasicFromEnv = launchSwitch.experimentsBasicFromEnv;

export function isExperimentsBasicOn() {
  return launchSwitch.experimentsBasicOn();
}

export function experimentSurfaceOf({
  prototype = false,
  basic = launchSwitch.EXPERIMENTS_BASIC_DEFAULT,
  showUnreleased = false,
} = {}) {
  return prototype || basic || showUnreleased ? "dsx" : "classic";
}

export function useExperimentSurface() {
  return experimentSurfaceOf({
    prototype: isPrototypeMode(),
    basic: isExperimentsBasicOn(),
    // Read the switch optionally so the same selector works on a build
    // whose launch module does not export it.
    showUnreleased:
      "SHOW_UNRELEASED_PARTS" in launchSwitch &&
      Reflect.get(launchSwitch, "SHOW_UNRELEASED_PARTS") === true,
  });
}
