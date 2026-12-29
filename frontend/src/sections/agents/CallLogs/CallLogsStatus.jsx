import { Box } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { callStatusCellStyle } from "../constants";
import capitalize from "lodash/capitalize";

// Call statuses the product shows, with the role each one takes. Anything
// the run-status map already knows resolves from the status itself.
const CALL_STATUS_ROLE = {
  // A call that ended normally reads as done-and-fine (green), as in the
  // live product, unlike a run, where "completed" says nothing about pass.
  completed: "success",
  dropped: "warning",
  "not-connected": "danger",
};

export const CallLogsStatus = ({ value }) => {
  if (!value) return "-";

  const statusKey = String(value).toLowerCase();
  const statusConfig = callStatusCellStyle[statusKey];

  if (!statusConfig) return value; // fallback if status not mapped

  return (
    <Box
      sx={{
        height: "100%",
        display: "flex",
        alignItems: "center",
      }}
    >
      <StatusBadge
        status={statusKey}
        role={CALL_STATUS_ROLE[statusKey]}
        label={capitalize(value.replace(/-/g, " "))}
      />
    </Box>
  );
};

CallLogsStatus.propTypes = {
  value: PropTypes.string,
};
