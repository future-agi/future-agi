import React from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";

// Rules and patterns that were saved before a save refused them. The gateway
// passes over each one, so its check is on and that part stops nothing.
export default function ChecksThatCannotRun({ reasons = [] }) {
  if (!reasons.length) return null;
  return (
    <Alert severity="warning" data-testid="guardrail-checks-cannot-run">
      <AlertTitle>A saved check cannot run</AlertTitle>
      The gateway passes over what it cannot read, so this stops nothing.
      Correct it where it was saved, or turn the check off.
      <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.5 }}>
        {reasons.map((reason) => (
          <Box component="li" key={reason} sx={{ overflowWrap: "anywhere" }}>
            {reason}
          </Box>
        ))}
      </Box>
    </Alert>
  );
}

ChecksThatCannotRun.propTypes = {
  reasons: PropTypes.arrayOf(PropTypes.string),
};
