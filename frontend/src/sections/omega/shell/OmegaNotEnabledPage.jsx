/* eslint-disable react-refresh/only-export-components */
import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import { Helmet } from "react-helmet-async";
import { Navigate } from "react-router-dom";

import { useAuthContext } from "src/auth/hooks";

import FeatureOffState from "src/components/feature-off-state";
import { LoadingScreen } from "src/components/loading-screen";

import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared/signInProbe";

import OmegaEmptyState from "./OmegaEmptyState";
import {
  GATEWAY_STATE,
  askGatewayNow,
  useGatewayProbeState,
  watchGateway,
} from "./gatewayProbe";
import ProductNotEnabledYetView from "./ProductNotEnabledYet";
import { OMEGA_PRODUCTS, REQUEST_ACCESS_HREF } from "./rollout";
import { useOmegaProducts } from "./useOmegaProducts";

// Shown at every console path when the console switch is off (flags.js). The
// paths stay registered with this page (routes/sections/omega.jsx), so a deep
// link says why instead of falling to the 404. It is the app's one off-state
// shape (components/feature-off-state): a page header naming the feature and
// what it does, a card that says it is off and who can turn it on (once),
// the self-host guide and a link to send to an admin. The switch's name and
// the restart sit in the collapsed "For admins" section only.
// The heading is the sidebar label that stays lit on these pages.
// All of that is for a self-hosted install. On hosted nobody who reads the page
// can turn anything on, so it answers as ProductGate does there: request access
// for a product that the public website lists, the standard 404 for the rest.
export const OMEGA_NOT_ENABLED_HEADER = "Sandboxes";
export const OMEGA_NOT_ENABLED_SUMMARY =
  "Run AI agents and give them isolated sandboxes for running code.";
export const OMEGA_NOT_ENABLED_TITLE = "Agents and sandboxes aren't turned on";
export const OMEGA_NOT_ENABLED_LINE =
  "An administrator can turn them on for this deployment.";
export const OMEGA_MEMBER_LINE = "Ask a workspace admin to turn this on";
// The roles the app's settings pages treat as workspace admins.
const ADMIN_ROLES = ["Owner", "Admin"];
export const OMEGA_SETUP_DOCS = "https://docs.futureagi.com/docs/self-hosting";

export const OMEGA_GATEWAY_GUIDE =
  "https://github.com/future-agi/future-agi/blob/main/INSTALLATION.md#sandboxes-on-omega-ee-optional";

// Every step the switch needs, in order. The switch alone is not enough: the
// gateway must answer at /omega/api, and the server admits each organization
// to each product (omega_rollout). A product not admitted on a self-hosted
// install says so on its own page (SandboxesNotAdmitted.jsx), not a 404.
const ADMIN_DETAILS = (
  <>
    <p>
      Agents and sandboxes need the Sandboxes gateway on this site at{" "}
      <code>/omega/api</code>. With Helm, set <code>omega.enabled: true</code>.
      Docker Compose doesn&apos;t start it: start it and route{" "}
      <code>/omega/api</code> to it as the{" "}
      <a href={OMEGA_GATEWAY_GUIDE} target="_blank" rel="noopener noreferrer">
        gateway setup guide
      </a>{" "}
      shows.
    </p>
    <p>
      Left empty, the frontend turns them on by itself when the agent gateway
      answers its health check. While this page is open it asks again every 30
      seconds, and opens when the gateway answers. No restart is needed.
    </p>
    <p>
      To turn them on without asking, set <code>VITE_OMEGA_CONSOLE=1</code> in
      the frontend&apos;s runtime config. Then restart the frontend.
    </p>
    <p>
      Then admit your organization to each product. In the API container, staff
      holding <code>omega_rollout.operate_rollout</code> runs{" "}
      <code>
        python manage.py omega_rollout allow sandboxes --org &lt;organization
        id&gt; --cohort staff --actor &lt;their email&gt; --reason
        &quot;...&quot;
      </code>
      . Until then, Sandboxes says the organization isn&apos;t admitted.
    </p>
  </>
);

// The gateway has not answered (gatewayProbe.js, SILENT). Nobody knows then
// whether the products are turned on, so the page does not say that they
// aren't. It asks again by itself; when the gateway answers, the router puts the
// page that belongs here in its place.
export const OMEGA_NO_ANSWER_TITLE =
  "Agents and sandboxes can't be opened right now";
export const OMEGA_NO_ANSWER_LINE =
  "The server didn't answer. This page keeps trying and opens as soon as it does.";
// One lost question is over in a second or two: the page is still loading.
export const OMEGA_NO_ANSWER_AFTER_MS = 4000;

function OmegaNoAnswer() {
  const [late, setLate] = useState(false);
  const [asking, setAsking] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setLate(true), OMEGA_NO_ANSWER_AFTER_MS);
    return () => clearTimeout(timer);
  }, []);
  if (!late) return <LoadingScreen sx={undefined} />;
  const tryAgain = async () => {
    setAsking(true);
    await askGatewayNow();
    setAsking(false);
  };
  return (
    <OmegaEmptyState
      icon="sandboxes"
      title={OMEGA_NO_ANSWER_TITLE}
      description={OMEGA_NO_ANSWER_LINE}
      action={
        <Button
          variant="outlined"
          size="small"
          disabled={asking}
          onClick={tryAgain}
        >
          Try again
        </Button>
      }
    />
  );
}

function OmegaSignInExpired() {
  return (
    <OmegaEmptyState
      icon="sandboxes"
      title={SIGN_IN_EXPIRED_TITLE}
      description={SIGN_IN_EXPIRED_DESCRIPTION}
      action={
        <Button
          variant="outlined"
          size="small"
          onClick={() => window.location.reload()}
        >
          {SIGN_IN_EXPIRED_ACTION}
        </Button>
      }
    />
  );
}

export default function OmegaNotEnabledPage({ standalone = false, product }) {
  const { user } = useAuthContext() || {};
  const { isLoading, isHosted, isSelfHosted } = useOmegaProducts();
  // The operator's steps wait until the server has said that this is an
  // install of its own.
  const isAdmin = isSelfHosted && ADMIN_ROLES.includes(user?.organization_role);
  const probeState = useGatewayProbeState();
  const silent = probeState === GATEWAY_STATE.SILENT;
  const signInExpired = probeState === GATEWAY_STATE.SIGN_IN_EXPIRED;
  useEffect(() => watchGateway(), []);
  if (!silent && !signInExpired && isLoading)
    return <LoadingScreen sx={undefined} />;
  if (!silent && !signInExpired && isHosted) {
    return REQUEST_ACCESS_HREF[product] ? (
      <ProductNotEnabledYetView product={product} />
    ) : (
      <Navigate to="/404" replace />
    );
  }
  const state = signInExpired ? (
    <>
      <Helmet>
        <title>{OMEGA_NOT_ENABLED_HEADER}</title>
      </Helmet>
      <OmegaSignInExpired />
    </>
  ) : silent ? (
    <>
      <Helmet>
        <title>{OMEGA_NOT_ENABLED_HEADER}</title>
      </Helmet>
      <OmegaNoAnswer />
    </>
  ) : (
    <>
      <Helmet>
        <title>{OMEGA_NOT_ENABLED_HEADER}</title>
      </Helmet>
      <FeatureOffState
        testId="omega-not-enabled"
        title={OMEGA_NOT_ENABLED_HEADER}
        summary={OMEGA_NOT_ENABLED_SUMMARY}
        status={OMEGA_NOT_ENABLED_TITLE}
        adminLine={isAdmin ? OMEGA_NOT_ENABLED_LINE : OMEGA_MEMBER_LINE}
        docsHref={OMEGA_SETUP_DOCS}
        adminDetails={isAdmin ? ADMIN_DETAILS : null}
      />
    </>
  );
  if (!standalone) return state;
  // /dashboard/console/* renders outside DashboardLayout: the plain page.
  return (
    <Box
      sx={{
        minHeight: "100vh",
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.default",
      }}
    >
      {state}
    </Box>
  );
}

OmegaNotEnabledPage.propTypes = {
  standalone: PropTypes.bool,
  /** The product whose address was opened; none for an address of no product. */
  product: PropTypes.oneOf(OMEGA_PRODUCTS),
};
