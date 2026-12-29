/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";

import { useAuthContext } from "src/auth/hooks";
import FeatureOffState from "src/components/feature-off-state";

import { OMEGA_GATEWAY_GUIDE } from "./OmegaNotEnabledPage";
import ProductGate from "./ProductGate";
import { OMEGA_PRODUCT, PRODUCT_STATUS } from "./rollout";
import { useOmegaProducts } from "./useOmegaProducts";

// The Omega switch is on (VITE_OMEGA_CONSOLE=1, or the gateway answered), but
// the server does not admit this organization to Sandboxes (omega_rollout).
// On a self-hosted install that is a setup step, not a hidden product, so
// instead of the standard 404 the page says what is missing and who can fix
// it: an admin reads the admission step under For admins, a member who to
// ask. On hosted, ProductGate shows a request-access state instead, because
// the public website lists Sandboxes (OME-1753).

const STATUS = "Sandboxes aren't turned on for this organization";
const CAUSE = "This organization isn't admitted to Sandboxes.";
const ADMIN_LINE = `${CAUSE} You or your deployment admin can admit it: open For admins for the step.`;
const MEMBER_LINE = `${CAUSE} Ask your workspace admin (an Owner or Admin of this workspace) to get Sandboxes turned on.`;

const ADMIN_DETAILS = (
  <>
    <p>
      In the API container, staff holding{" "}
      <code>omega_rollout.operate_rollout</code> runs{" "}
      <code>
        python manage.py omega_rollout allow sandboxes --org &lt;organization
        id&gt; --cohort staff --actor &lt;their email&gt; --reason
        &quot;...&quot;
      </code>
      . Then reload this page.
    </p>
    <p>
      Sandboxes also need the Sandboxes gateway on this site at{" "}
      <code>/omega/api</code>; the setup guide shows how to start it.
    </p>
  </>
);

export function SandboxesNotAdmitted({ adminRoles }) {
  const { user, role } = useAuthContext() || {};
  const orgRole = user?.organization_role;
  const isAdmin = Boolean(
    (orgRole && adminRoles.includes(orgRole)) ||
      (role && adminRoles.includes(role)),
  );
  return (
    <>
      <Helmet>
        <title>Sandboxes</title>
      </Helmet>
      <FeatureOffState
        testId="sandboxes-not-admitted"
        title="Sandboxes"
        status={STATUS}
        adminLine={isAdmin ? ADMIN_LINE : MEMBER_LINE}
        docsHref={OMEGA_GATEWAY_GUIDE}
        adminDetails={isAdmin ? ADMIN_DETAILS : null}
      />
    </>
  );
}

SandboxesNotAdmitted.propTypes = {
  adminRoles: PropTypes.arrayOf(PropTypes.string).isRequired,
};

/** ProductGate for Sandboxes: off hosted, the cause page instead of the 404. */
export default function SandboxesGate({ adminRoles, children }) {
  // Hosted is read from the same capabilities answer (display_mode=cloud),
  // not a second deployment-mode query.
  const { statusOf, isHosted } = useOmegaProducts();
  if (
    statusOf(OMEGA_PRODUCT.SANDBOXES) === PRODUCT_STATUS.HIDDEN &&
    !isHosted
  ) {
    return <SandboxesNotAdmitted adminRoles={adminRoles} />;
  }
  return (
    <ProductGate product={OMEGA_PRODUCT.SANDBOXES}>{children}</ProductGate>
  );
}

SandboxesGate.propTypes = {
  adminRoles: PropTypes.arrayOf(PropTypes.string).isRequired,
  children: PropTypes.node,
};
