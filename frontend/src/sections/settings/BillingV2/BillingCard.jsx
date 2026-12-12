import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { dsRadius } from "src/theme/ds-tokens";

// One Billing section: a flat surface with a 1px divider border, the same
// look as the shared Section "panel". Section itself is not used here because
// a panel inside a panel drops its border, and these cards hold panels
// (payment-method rows, budget rows, empty states).
export default function BillingCard({ children, sx, ...other }) {
  return (
    <Box
      component="section"
      {...other}
      sx={{
        p: { xs: 2.5, sm: 3 },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
        bgcolor: "background.paper",
        minWidth: 0,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}

BillingCard.propTypes = {
  children: PropTypes.node,
  sx: PropTypes.object,
};
