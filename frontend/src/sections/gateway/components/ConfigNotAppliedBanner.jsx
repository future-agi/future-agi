import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Link from "@mui/material/Link";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

const ORG_CONFIG_TAB = `${paths.dashboard.gateway.settings}?tab=org-config`;

/**
 * Shown on the Gateway Overview while the gateway is not running the org's
 * active config: its last sync left it out (views/gateway.py list,
 * `config_delivery`). It stays until a later read says the config was
 * taken; saving or activating a config re-reads it (useOrgConfig.js).
 */
export default function ConfigNotAppliedBanner({ delivery, sx }) {
  if (delivery?.skipped !== true) return null;
  const reason = typeof delivery.error === "string" ? delivery.error : "";

  return (
    <Alert severity="error" data-testid="config-not-applied-banner" sx={sx}>
      <AlertTitle>The gateway did not apply your active config</AlertTitle>
      {reason && <>{reason} </>}
      Until this is fixed, the gateway runs without this organization&apos;s
      settings. Fix the config and save it again, or activate an earlier
      version, in{" "}
      <Link
        color="text.link"
        component={RouterLink}
        href={ORG_CONFIG_TAB}
        underline="hover"
        fontWeight="fontWeightMedium"
      >
        Org config
      </Link>
      .
    </Alert>
  );
}

ConfigNotAppliedBanner.propTypes = {
  delivery: PropTypes.shape({
    skipped: PropTypes.bool,
    error: PropTypes.string,
  }),
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array]),
};
