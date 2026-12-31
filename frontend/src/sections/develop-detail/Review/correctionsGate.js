import { isSurfaceShown } from "src/launch/launchSwitch";

// The corrections routes are served and scoped to the dataset; the launch
// list ships the surface shown and it needs no claim, like dataset sharing.
export function correctionsEnabled() {
  return isSurfaceShown("dataset.collab.corrections");
}
