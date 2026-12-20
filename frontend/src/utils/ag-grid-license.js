// Which AG Grid build the app runs.
//
// AG Grid Enterprise needs a licence key. Without one the app runs AG Grid
// Community (MIT) only: an unlicensed Enterprise build shows a "For Trial Use
// Only" watermark and logs a licence banner on every grid page. The key is
// AG_GRID_LICENSE_KEY from config-global.js: config.js (written by
// docker-entrypoint.sh when the UI container starts) first, then the build.
import { AG_GRID_LICENSE_KEY } from "src/config-global";

// Tests pin the mode with this global instead of a key: setupTests.js sets
// "enterprise" so the grid tests keep exercising the Enterprise path they
// were written for, and the Community tests set "community".
export const AG_GRID_MODE_OVERRIDE = "__FUTURE_AGI_AG_GRID_MODE__";

export function getAgGridLicenseKey(key = AG_GRID_LICENSE_KEY) {
  return typeof key === "string" ? key.trim() : "";
}

export function isAgGridEnterpriseEnabled() {
  const forced = globalThis[AG_GRID_MODE_OVERRIDE];
  if (forced === "enterprise") return true;
  if (forced === "community") return false;
  return getAgGridLicenseKey() !== "";
}
