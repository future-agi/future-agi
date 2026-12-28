/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";

import { useAuthContext } from "src/auth/hooks";
import FeatureOffState from "src/components/feature-off-state";

import {
  OMEGA_PRODUCT,
  OMEGA_PRODUCTS,
  PRODUCT_LABEL,
  REQUEST_ACCESS_HREF,
} from "./rollout";

const ADMIN_ROLES = ["Owner", "Admin", "workspace_admin"];
export const PLURAL_PRODUCTS = new Set([
  OMEGA_PRODUCT.DEPLOYMENTS,
  OMEGA_PRODUCT.SANDBOXES,
]);

export function useIsAdmin() {
  const { user, role } = useAuthContext() || {};
  const orgRole = user?.organization_role;
  return Boolean(
    (orgRole && ADMIN_ROLES.includes(orgRole)) ||
      (role && ADMIN_ROLES.includes(role)),
  );
}

// Hosted, not admitted, publicly listed product: say it is not on for this
// workspace yet and offer one real step (request access). No operator
// details: on hosted only Future AGI staff admit an organization. An admin is
// not offered a link to send to their admin.
export default function ProductNotEnabledYetView({ product }) {
  const isAdmin = useIsAdmin();
  const label = PRODUCT_LABEL[product] || product;
  const verb = PLURAL_PRODUCTS.has(product) ? "aren't" : "isn't";
  return (
    <>
      <Helmet>
        <title>{label}</title>
      </Helmet>
      <FeatureOffState
        testId={`product-not-enabled-yet-${product}`}
        title={label}
        status={`${label} ${verb} enabled for this workspace yet`}
        adminLine={`${label} is opening to workspaces in stages. Request access and Future AGI will let you know when it is turned on for your organization.`}
        docsHref={REQUEST_ACCESS_HREF[product]}
        docsLabel="Request access"
        copyLink={!isAdmin}
      />
    </>
  );
}

ProductNotEnabledYetView.propTypes = {
  product: PropTypes.oneOf(OMEGA_PRODUCTS).isRequired,
};
