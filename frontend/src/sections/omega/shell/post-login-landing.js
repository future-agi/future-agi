// Where a person lands after signing in or visiting "/".
//
// First visits and unknown values always open Future AGI (never Omega Console
// by default). Returning users reopen their last-opened top-level product
// section (Future AGI, AI Gateway, or Omega Console). Reopening Omega Console
// fails closed: it opens Console Chat only when Omega Console is enabled, the
// gateway is reachable, /api/capabilities/ admits omega_console, and the user
// is not a Viewer or Operator.

import { paths } from "src/routes/paths";

import { CONSOLE_BASE_PATH } from "../console/console-config";
import { isConsoleClosed } from "./omega-access";
import {
  GATEWAY_LANDING_PATH,
  PRODUCT,
  defaultLandingPath,
  resolveSectionLandingPath,
} from "./products";
import { PRODUCT_STATUS } from "./rollout";

export const OMEGA_LANDING_PATH = paths.dashboard.omegaLanding;
export const CONSOLE_CHAT_PATH = `${CONSOLE_BASE_PATH}/chat`;
export { GATEWAY_LANDING_PATH, defaultLandingPath, resolveSectionLandingPath };

/**
 * Where a Viewer or an Operator (who cannot open Omega Console) lands when
 * their remembered section is Omega Console: both can read Observe, in
 * self-hosted and cloud deployments.
 */
export const viewerLandingPath = () => paths.dashboard.observe;

/**
 * Where the landing route goes, or null while Omega Console admission is still
 * loading for a user whose last-opened section is Omega Console.
 * @param {string} consoleStatus PRODUCT_STATUS of the Console for this workspace
 * @param {boolean} isOSS
 * @param {{ consoleAccess?: string, lastProduct?: string | null, omegaEnabled?: boolean, noGateway?: boolean }} [options]
 */
export function landingTarget(consoleStatus, isOSS, options = {}) {
  const {
    consoleAccess,
    lastProduct = null,
    omegaEnabled = true,
    noGateway = false,
  } = options;

  if (lastProduct === PRODUCT.AI_GATEWAY) {
    return GATEWAY_LANDING_PATH;
  }

  if (lastProduct !== PRODUCT.OMEGA_CONSOLE) {
    return defaultLandingPath(isOSS);
  }

  if (!omegaEnabled || noGateway) {
    return defaultLandingPath(isOSS);
  }
  if (consoleStatus === PRODUCT_STATUS.LOADING) return null;
  if (isConsoleClosed(consoleAccess)) {
    return viewerLandingPath();
  }
  return consoleStatus === PRODUCT_STATUS.ADMITTED
    ? CONSOLE_CHAT_PATH
    : defaultLandingPath(isOSS);
}
