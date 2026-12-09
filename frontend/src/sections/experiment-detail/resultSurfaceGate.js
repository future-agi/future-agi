import { isSurfaceShown, launchState } from "src/launch/launchSwitch";

// These result doors need a walked claim in launch builds even when unreleased
// visibility is on. Other result surfaces keep their existing launch policy.
export function claimedResultSurfaceShown(id) {
  const state = launchState();
  return (
    isSurfaceShown(id) &&
    (!state.launch || (state.experimentsBasic && state.madeReal.has(id)))
  );
}
