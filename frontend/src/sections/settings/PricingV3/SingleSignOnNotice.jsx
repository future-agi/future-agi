import React from "react";
import PropTypes from "prop-types";
import { Alert, Link } from "@mui/material";
import useSingleSignOn from "./useSingleSignOn";

/** The day of the removal and the 13 days after it. The server counts in UTC too. */
const DAYS_AFTER_TODAY = 13;

const lastDay = (removedOn) => {
  const start = Date.parse(removedOn) || Date.now();
  return new Date(start + DAYS_AFTER_TODAY * 86_400_000).toLocaleDateString(
    "en-US",
    { year: "numeric", month: "long", day: "numeric", timeZone: "UTC" },
  );
};

/**
 * Single sign-on goes on for some days after the Security Pack, and then ends for
 * everybody in the organization. While it is on, "Forgot password" sends nothing, and
 * no page switches it off. So whoever removes the pack reads this first; the removal
 * is not refused. `removedOn` is a later day on which the pack ends, YYYY-MM-DD.
 */
export default function SingleSignOnNotice({ removedOn }) {
  const isOn = useSingleSignOn();
  if (isOn === undefined || isOn === false) return null;

  return (
    <Alert severity="warning" data-testid="single-sign-on-ends" sx={{ my: 2 }}>
      {isOn
        ? "Single sign-on is on for your organization. It alone goes on"
        : "If your organization uses single sign-on, it alone goes on"}
      {` until ${lastDay(removedOn)} (UTC). `}
      After that day nobody can sign in with it any more, and &quot;Forgot
      password&quot; does not work while it is on. Before then, write to{" "}
      <Link href="mailto:support@futureagi.com">support@futureagi.com</Link> to
      have it switched off. Then everybody can set a password.
    </Alert>
  );
}

SingleSignOnNotice.propTypes = { removedOn: PropTypes.string };
