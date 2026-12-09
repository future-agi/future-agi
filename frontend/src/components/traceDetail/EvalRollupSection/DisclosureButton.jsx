import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";

import Iconify from "src/components/iconify";

// One look for every show/hide toggle in the breakdown: a chevron that turns
// with the state, on the same light grey fill at rest (so one toggle never
// reads as plain text beside another that looks like a chip).
const DisclosureButton = ({ open, onClick, children, sx }) => (
  <Button
    size="small"
    color="inherit"
    aria-expanded={open}
    onClick={onClick}
    startIcon={
      <Iconify
        icon={
          open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
        }
        width={14}
      />
    }
    sx={{
      px: 1,
      py: 0.25,
      minHeight: 0,
      fontWeight: 500,
      color: "text.primary",
      bgcolor: "action.hover",
      "&:hover": { bgcolor: "action.selected" },
      "& .MuiButton-startIcon": { mr: 0.5 },
      ...sx,
    }}
  >
    {children}
  </Button>
);

DisclosureButton.propTypes = {
  open: PropTypes.bool.isRequired,
  onClick: PropTypes.func.isRequired,
  children: PropTypes.node.isRequired,
  sx: PropTypes.object,
};

export default DisclosureButton;
