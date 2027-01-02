// What the audit log pages show in place of the events when the license or
// plan does not include them (auditAccessDenial in auditModel.js).
import { Alert, AlertTitle, Button } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  CONTACT_URL,
  REASONS,
} from "src/components/oss-upgrade-gate/constants";
import { paths } from "src/routes/paths";

export default function AuditAccessNotice({ code, testIdPrefix }) {
  if (code === "PLAN_FEATURE_MISSING") {
    return (
      <Alert
        severity="info"
        sx={{ my: 2 }}
        data-testid={`${testIdPrefix}-plan-required`}
        action={
          <Button
            size="small"
            color="inherit"
            component={RouterLink}
            to={paths.dashboard.settings.pricing}
          >
            Plans &amp; Pricing
          </Button>
        }
      >
        Audit logs are part of the Security Pack or Enterprise.
      </Alert>
    );
  }

  const reason = REASONS[code];
  const link = reason.toLicense
    ? { component: RouterLink, to: paths.dashboard.settings.eeLicenses }
    : { href: CONTACT_URL, target: "_blank", rel: "noopener noreferrer" };
  return (
    <Alert
      severity="info"
      data-testid={`${testIdPrefix}-license-required`}
      action={
        <Button size="small" color="inherit" {...link}>
          {reason.label}
        </Button>
      }
    >
      <AlertTitle>A license is required to view the audit log</AlertTitle>
      Your organization still records audit events. {reason.needs}
    </Alert>
  );
}

AuditAccessNotice.propTypes = {
  /** A code that auditAccessDenial returned. */
  code: PropTypes.string.isRequired,
  testIdPrefix: PropTypes.string.isRequired,
};
