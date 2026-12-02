import React from "react";
import PropTypes from "prop-types";
import { Box } from "@mui/material";
import RightSectionAuth from "./RightSectionAuth";

// ----------------------------------------------------------------------

// Shared two-column shell for the auth screens: the form on the left and the
// promo panel on the right. From `md` up it is the original 50/50 desktop
// layout. Below `md` the form takes the full width and the promo panel is
// hidden, so the screens fit a phone without horizontal scrolling.
export default function AuthTwoColumnLayout({
  children,
  aside = <RightSectionAuth />,
  formPaneSx,
  contentSx,
}) {
  return (
    <Box
      data-testid="auth-two-column-layout"
      sx={{
        width: "100%",
        minHeight: "100vh",
        display: "flex",
        flexDirection: { xs: "column", md: "row" },
      }}
    >
      {/* Left side - form */}
      <Box
        data-testid="auth-form-pane"
        sx={{
          flex: { xs: 1, md: "none" },
          width: { xs: "100%", md: "50%" },
          height: { xs: "auto", md: "100vh" },
          display: "flex",
          justifyContent: "center",
          bgcolor: "background.paper",
          overflowY: "auto",
          ...formPaneSx,
        }}
      >
        <Box
          sx={{
            maxWidth: "640px",
            width: "100%",
            px: { xs: 2.5, sm: 5, md: 10 },
            paddingY: { xs: "48px", md: "100px" },
            height: "fit-content",
            ...contentSx,
          }}
        >
          {children}
        </Box>
      </Box>

      {/* Right side - promo panel (desktop only) */}
      <Box
        data-testid="auth-aside-pane"
        sx={{
          display: { xs: "none", md: "block" },
          width: "50%",
          height: "100vh",
          backgroundColor: "background.neutral",
        }}
      >
        {aside}
      </Box>
    </Box>
  );
}

AuthTwoColumnLayout.propTypes = {
  children: PropTypes.node,
  aside: PropTypes.node,
  formPaneSx: PropTypes.object,
  contentSx: PropTypes.object,
};
