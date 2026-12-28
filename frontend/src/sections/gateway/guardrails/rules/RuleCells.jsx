import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { GatewayStatusChip } from "../../components/frame";
import { actionName } from "../catalog/actions";

const ACTION_TONES = {
  block: "error",
  warn: "warning",
  mask: "warning",
  log: "neutral",
};

/** The action the gateway runs for a rule. */
export function ActionChip({ action }) {
  return (
    <GatewayStatusChip
      tone={ACTION_TONES[action] || "neutral"}
      label={actionName(action)}
      showIcon={false}
    />
  );
}
ActionChip.propTypes = { action: PropTypes.string };

// The rule's name only. Its id is not content: the rule's drawer offers it
// behind Copy reference, once, instead of a button on every row.
export function RuleCell({ data }) {
  const policyLabel = data.policyOwned
    ? data.policyOwner?.name
      ? `Managed by ${data.policyOwner.name}`
      : "Managed by policy"
    : null;
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        height: "100%",
        minWidth: 0,
      }}
    >
      <Typography typography="s1" color="text.primary" noWrap>
        {data.label}
      </Typography>
      {policyLabel && (
        <Typography typography="s3" color="text.secondary" noWrap>
          {policyLabel}
        </Typography>
      )}
    </Box>
  );
}
RuleCell.propTypes = { data: PropTypes.object.isRequired };
