/* eslint-disable react-refresh/only-export-components */
import React from "react";
import Link from "@mui/material/Link";

/**
 * What to do when Omega answers `deployments_unavailable` (503): Deployments
 * are not turned on for this install. Owners and admins, who can act on it,
 * get the set-up step; everyone else is told whom to ask. The step is Future
 * AGI copy keyed on the answer's code and `reason`, never on its words.
 */

/** The public self-hosting guide's dedicated deployment engine steps. */
export const DEPLOY_ENGINE_GUIDE =
  "https://docs.futureagi.com/docs/self-hosting/installation#provision-the-dedicated-deployments-engine-optional";

/**
 * The `reason` Omega EE gives when it runs deployments only on a dedicated
 * engine and none is set up (project-deployments/wiring.ts,
 * HOSTED_LOCAL_DEPLOYMENTS_REFUSAL). Read from `error.reason` or
 * `error.detail.reason` (describeBody in shared/omegaStates.js).
 */
export const ENGINE_REQUIRED_REASON = "dedicated_engine_required";

/** The engine settings EE reads (project-deployments/engine-address.ts ENGINE_ADDRESS_ENV). */
export const ENGINE_SETTINGS = [
  "OMEGA_WORKSPACE_DEPLOY_ENGINE_ADDRESS",
  "OMEGA_WORKSPACE_DEPLOY_PORT_RANGE",
];

export const MEMBER_HINT =
  "Ask an owner or admin of the organization to turn Deployments on.";
/** The Agents tab's hosted-source line when Deployments are off. */
export const DEPLOYMENTS_OFF_TEXT =
  "Deployments aren't turned on here, so hosted agents can't be listed.";
export const GUIDE_LINK_TEXT = "Deployment engine setup guide";

export const isDeploymentsOff = (error) =>
  error?.code === "deployments_unavailable";

function GuideLink() {
  return (
    <Link
      href={DEPLOY_ENGINE_GUIDE}
      target="_blank"
      rel="noopener noreferrer"
      underline="always"
      data-testid="deploy-engine-guide"
    >
      {GUIDE_LINK_TEXT}
    </Link>
  );
}

const EngineStep = () => (
  <span data-testid="deploy-engine-step">
    Deployments here run only on a dedicated deployment engine, and none is set
    up. On Omega EE, set <code>{ENGINE_SETTINGS[0]}</code> and{" "}
    <code>{ENGINE_SETTINGS[1]}</code>, point <code>DOCKER_HOST</code> at the
    engine over TLS (<code>DOCKER_TLS_VERIFY=1</code> and{" "}
    <code>DOCKER_CERT_PATH</code>), then restart Omega EE. <GuideLink />
  </span>
);

const GuidePointer = () => (
  <span data-testid="deploy-engine-pointer">
    If you host Future AGI yourself, the self-hosting guide lists what
    Deployments needs, including the dedicated deployment engine. <GuideLink />
  </span>
);

/**
 * The hint under a `deployments_unavailable` answer, or null for any other
 * failure. `canManage`: the person is a workspace owner or admin
 * (code/manageRole.js); unknown is "may not".
 */
export function deploymentsOffHint(error, { canManage = false } = {}) {
  if (!isDeploymentsOff(error)) return null;
  if (!canManage) return MEMBER_HINT;
  const reason = error.reason ?? error.detail?.reason ?? null;
  return reason === ENGINE_REQUIRED_REASON ? <EngineStep /> : <GuidePointer />;
}
