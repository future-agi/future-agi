import React from "react";
import { Box } from "@mui/material";

// The focus anchor at the top of the page content inside <main>, after any
// top bar <main> holds, so the next Tab after skipping reaches the page.
export const MAIN_CONTENT_START_ID = "main-content-start";

/**
 * `Skip to content`: first in the tab order, visually hidden until focused;
 * moves focus past the shell to the start of the page content.
 */
export default function SkipLink() {
  return (
    <Box
      component="a"
      href={`#${MAIN_CONTENT_START_ID}`}
      onClick={(e) => {
        e.preventDefault();
        (
          document.getElementById(MAIN_CONTENT_START_ID) ??
          document.getElementById("main-content")
        )?.focus();
      }}
      sx={{
        position: "fixed",
        top: "calc(8px + var(--fa-proto-label-h, 0px))",
        left: 8,
        zIndex: 2000,
        px: 1.5,
        py: 0.75,
        borderRadius: 1,
        typography: "s1",
        fontWeight: "fontWeightMedium",
        bgcolor: "background.paper",
        color: "primary.main",
        border: "1px solid",
        borderColor: "primary.main",
        textDecoration: "none",
        transform: "translateY(-200%)",
        transition: "transform 120ms ease",
        "&:focus, &:focus-visible": {
          transform: "translateY(0)",
          outline: "2px solid",
          outlineColor: "primary.main",
          outlineOffset: 2,
        },
      }}
    >
      Skip to content
    </Box>
  );
}
