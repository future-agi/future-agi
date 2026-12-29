import {
  isSurfaceShown,
  launchState,
  showUnreleasedParts,
} from "src/launch/launchSwitch";

// The corrections routes are served and scoped to the dataset. A launch build
// offers them with the show-unreleased switch on; with it off they need the
// COLLAB owner's claim.
export function correctionsEnabled() {
  const state = launchState();
  return (
    !state.launch ||
    ((showUnreleasedParts() ||
      state.madeReal.has("dataset.collab.corrections")) &&
      isSurfaceShown("dataset.collab.corrections"))
  );
}
