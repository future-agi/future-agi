import React, { useEffect, useRef } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";

import { takeWorkspaceSwitchFocus } from "src/layouts/dashboard/WorkspaceSwitcher/switchFocus";

import ProductSwitcher from "./ProductSwitcher";
import { OmegaIcon } from "./icons";

// Narrow screens on Omega routes only: a slim bar that opens the host's nav
// drawer, with the product switcher beside it. `end` sits at the bar's right
// edge (the layout puts the Falcon AI launcher there, so nothing floats over
// the page at phone width).
export default function OmegaMobileBar({
  onOpenNav,
  end = null,
  navOpen,
  navControls,
}) {
  const openNavRef = useRef(null);
  // Below md the workspace switcher lives in the closed navigation drawer.
  // After the reload a workspace switch does, focus comes back to the button
  // that opens it, where the person started, instead of the page body.
  useEffect(() => {
    if (takeWorkspaceSwitchFocus()) openNavRef.current?.focus();
  }, []);

  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      data-testid="omega-mobile-bar"
      sx={{
        flexShrink: 0,
        height: 48,
        px: 1,
        borderBottom: (theme) => `1px solid ${theme.palette.divider}`,
        backgroundColor: "background.paper",
        position: "sticky",
        top: 0,
        zIndex: (theme) => theme.zIndex.appBar,
      }}
    >
      <IconButton
        ref={openNavRef}
        aria-label="Open navigation"
        aria-controls={navControls}
        aria-expanded={navOpen}
        size="medium"
        onClick={onOpenNav}
        sx={{ color: "text.primary" }}
      >
        <OmegaIcon name="menu" size={20} />
      </IconButton>
      <ProductSwitcher fullWidthMenu sx={{ ml: 0 }} />
      {end && (
        <Box
          data-testid="omega-mobile-bar-end"
          sx={{ ml: "auto", display: "flex", alignItems: "center", pl: 1 }}
        >
          {end}
        </Box>
      )}
    </Stack>
  );
}

OmegaMobileBar.propTypes = {
  onOpenNav: PropTypes.func.isRequired,
  end: PropTypes.node,
  navOpen: PropTypes.bool,
  navControls: PropTypes.string,
};
