import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import { badgeText, inboxLabel } from "./console-inbox";

// The Console's parts of the product switcher (CP P10, P15): the Inbox count
// on the trigger and on the "Omega Console" entry. Every count has a text
// label for assistive technology. The menu itself holds the products only.

/** A small count beside the "Omega Console" entry. */
export function InboxCount({ inbox }) {
  const label = inboxLabel(inbox);
  if (!label) return null;
  return (
    <Box
      component="span"
      aria-label={label}
      data-testid="omega-console-inbox-count"
      sx={{
        minWidth: 20,
        height: 20,
        px: "6px",
        borderRadius: "10px",
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        fontSize: 12,
        fontWeight: 600,
        lineHeight: "20px",
        bgcolor: "primary.main",
        color: "primary.contrastText",
        flexShrink: 0,
      }}
    >
      {badgeText(inbox)}
    </Box>
  );
}

InboxCount.propTypes = { inbox: PropTypes.number };

/**
 * A dot on the switcher's mark while the Console has approvals waiting and
 * the user is elsewhere in Future AGI. The trigger's own label names it.
 */
export function TriggerDot({ inbox }) {
  if (!inboxLabel(inbox)) return null;
  return (
    <Box
      component="span"
      aria-hidden
      data-testid="omega-console-inbox-dot"
      sx={(theme) => ({
        position: "absolute",
        top: 2,
        right: 2,
        width: 8,
        height: 8,
        borderRadius: "50%",
        bgcolor: "primary.main",
        boxShadow: `0 0 0 2px ${theme.palette.background.paper}`,
      })}
    />
  );
}

TriggerDot.propTypes = { inbox: PropTypes.number };
