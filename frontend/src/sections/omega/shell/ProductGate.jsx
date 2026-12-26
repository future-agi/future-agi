import React, { Fragment, useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import { useIsFetching, useQueryClient } from "@tanstack/react-query";
import { Helmet } from "react-helmet-async";
import { Navigate } from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";
import FeatureOffState from "src/components/feature-off-state";
import { LoadingScreen } from "src/components/loading-screen";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";

import OmegaEmptyState from "./OmegaEmptyState";
import { OMEGA_GATEWAY_GUIDE } from "./OmegaNotEnabledPage";
import { PausedProductContext } from "./pausedProduct";
import {
  OMEGA_PRODUCT,
  OMEGA_PRODUCTS,
  PRODUCT_LABEL,
  PRODUCT_STATUS,
  REQUEST_ACCESS_HREF,
} from "./rollout";
import { useOmegaProducts } from "./useOmegaProducts";

// The route-level rollout gate (READINESS 3.13, RC-01). No route of a product
// renders unless the server admits this org and workspace:
//   - not admitted on hosted, for a product the public website already
//     advertises with an Open button (Omega Console, Sandboxes): a "not
//     enabled yet" state with a request-access link, never a 404, because a
//     visitor who signed up from the site lands here on their first click
//     (OME-1753). Nothing of the product renders and admission is unchanged;
//   - not admitted on hosted (or unknown deployment mode) for any other
//     product: Future AGI's standard 404, exactly as for an unknown URL, so a
//     dark product does not reveal itself;
//   - not admitted on a confirmed self-hosted install (oss / oss_locked /
//     enterprise): a clear FeatureOffState explaining what is missing and how
//     an admin admits the organization (matching SandboxesNotAdmitted);
//   - paused: Future AGI's own paused copy (never a 404, so the product does
//     not seem to vanish for its users). The Hub's pages stay open instead,
//     under a notice of their own: a paused Hub still serves reads and
//     take-downs (omega_rollout/hub_gate.py), and a maintainer who paused it
//     because of a bad entry has to reach that entry;
//   - the answer cannot be read: a retry state, and still nothing renders;
//   - while loading: the host's loading screen, never the product.
// Every one of these pages stands inside the app with its menu and Log out. A
// route that is not drawn inside the app itself (Omega Console) passes the
// layout as `refusalFrame`.

const ADMIN_ROLES = ["Owner", "Admin", "workspace_admin"];
const PLURAL_PRODUCTS = new Set([
  OMEGA_PRODUCT.DEPLOYMENTS,
  OMEGA_PRODUCT.SANDBOXES,
]);

const OPEN_WHILE_PAUSED = new Set([OMEGA_PRODUCT.HUB]);

const ICONS = {
  console: "console",
  sandboxes: "sandboxes",
  deployments: "deployments",
  studio_tab: "studio",
  hub: "hub",
};

function useIsAdmin() {
  const { user, role } = useAuthContext() || {};
  const orgRole = user?.organization_role;
  return Boolean(
    (orgRole && ADMIN_ROLES.includes(orgRole)) ||
      (role && ADMIN_ROLES.includes(role)),
  );
}

function ProductNotAdmittedView({ product }) {
  const isAdmin = useIsAdmin();
  const label = PRODUCT_LABEL[product] || product;
  const verb = PLURAL_PRODUCTS.has(product) ? "aren't" : "isn't";
  const status = `${label} ${verb} turned on for this organization`;
  const cause = `This organization isn't admitted to ${label}.`;
  const adminLine = isAdmin
    ? `${cause} You or your deployment admin can admit it: open For admins for the step.`
    : `${cause} Ask your workspace admin (an Owner or Admin of this workspace) to get ${label} turned on.`;

  const adminDetails = isAdmin ? (
    <>
      <p>
        In the API container, staff holding{" "}
        <code>omega_rollout.operate_rollout</code> runs{" "}
        <code>
          python manage.py omega_rollout allow {product} --org &lt;organization
          id&gt; --cohort staff --actor &lt;their email&gt; --reason
          &quot;...&quot;
        </code>
        . Then reload this page.
      </p>
      <p>
        {label} also needs the agent gateway on this site at{" "}
        <code>/omega/api</code>; the setup guide shows how to start it.
      </p>
    </>
  ) : null;

  return (
    <>
      <Helmet>
        <title>{label}</title>
      </Helmet>
      <FeatureOffState
        testId={`product-not-admitted-${product}`}
        title={label}
        status={status}
        adminLine={adminLine}
        docsHref={OMEGA_GATEWAY_GUIDE}
        adminDetails={adminDetails}
      />
    </>
  );
}

ProductNotAdmittedView.propTypes = {
  product: PropTypes.oneOf(OMEGA_PRODUCTS).isRequired,
};

// Hosted, not admitted, publicly listed product: say it is not on for this
// workspace yet and offer one real step (request access). No operator
// details: on hosted only Future AGI staff admit an organization. An admin is
// not offered a link to send to their admin.
function ProductNotEnabledYetView({ product }) {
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

// No query observer of its own: one would refetch on mount, flip the gate back
// to loading, unmount this view and loop. It only asks again when clicked.
function TryAgainButton() {
  const queryClient = useQueryClient();
  const isFetching = useIsFetching({ queryKey: CAPABILITIES_QUERY_KEY }) > 0;
  return (
    <Button
      variant="outlined"
      size="small"
      disabled={isFetching}
      onClick={() =>
        queryClient.refetchQueries({ queryKey: CAPABILITIES_QUERY_KEY })
      }
    >
      Try again
    </Button>
  );
}

export function ProductPausedView({ product }) {
  return (
    <OmegaEmptyState
      icon={ICONS[product]}
      title={`${PRODUCT_LABEL[product]} is paused`}
      description="This product is paused. Try again later."
      action={<TryAgainButton />}
    />
  );
}

ProductPausedView.propTypes = {
  product: PropTypes.oneOf(OMEGA_PRODUCTS).isRequired,
};

function ProductUnavailableView({ product }) {
  return (
    <OmegaEmptyState
      icon={ICONS[product]}
      title={`${PRODUCT_LABEL[product]} can't be opened right now`}
      description={
        product === "console"
          ? "Console access could not be confirmed. Try again."
          : "Future AGI couldn't confirm access just now. Try again in a few seconds."
      }
      action={<TryAgainButton />}
    />
  );
}

ProductUnavailableView.propTypes = {
  product: PropTypes.oneOf(OMEGA_PRODUCTS).isRequired,
};

export default function ProductGate({
  product,
  refusalFrame: Frame = Fragment,
  children,
}) {
  const { statusOf, isSelfHosted, isHosted } = useOmegaProducts();
  const status = statusOf(product);
  // The app's menu reads the same answer. After a failed read it asks again
  // as it appears, and the status is "loading" once more: the frame stays
  // then, or it would come and go without end.
  const [refused, setRefused] = useState(false);
  const isRefused =
    status !== PRODUCT_STATUS.ADMITTED &&
    (refused || status !== PRODUCT_STATUS.LOADING);
  if (isRefused !== refused) setRefused(isRefused);
  if (status === PRODUCT_STATUS.ADMITTED) return children;
  if (status === PRODUCT_STATUS.LOADING) {
    const loading = <LoadingScreen sx={undefined} />;
    return isRefused ? <Frame>{loading}</Frame> : loading;
  }
  if (status === PRODUCT_STATUS.PAUSED) {
    if (OPEN_WHILE_PAUSED.has(product)) {
      return (
        <PausedProductContext.Provider value>
          {children}
        </PausedProductContext.Provider>
      );
    }
    return (
      <Frame>
        <ProductPausedView product={product} />
      </Frame>
    );
  }
  if (status === PRODUCT_STATUS.UNAVAILABLE) {
    return (
      <Frame>
        <ProductUnavailableView product={product} />
      </Frame>
    );
  }
  if (isSelfHosted) {
    return (
      <Frame>
        <ProductNotAdmittedView product={product} />
      </Frame>
    );
  }
  if (isHosted && REQUEST_ACCESS_HREF[product]) {
    return (
      <Frame>
        <ProductNotEnabledYetView product={product} />
      </Frame>
    );
  }
  return <Navigate to="/404" replace />;
}

ProductGate.propTypes = {
  product: PropTypes.oneOf(OMEGA_PRODUCTS).isRequired,
  /** Around every page but the product itself, for a route outside the app's layout. */
  refusalFrame: PropTypes.elementType,
  children: PropTypes.node,
};
