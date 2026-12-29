/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { Helmet } from "react-helmet-async";

import OmegaBackLink from "../../shell/OmegaBackLink";
import { useIsProductPaused } from "../../shell/pausedProduct";

import HubPausedNotice from "./HubPausedNotice";
import HubPreviewBadge from "./HubPreviewBadge";

// Every Hub page is a size container, so a part of a page lays itself out by
// the page's own width (the app's sidebar open or closed), not the window's:
// in sx, `[hubPageQuery("(min-width: 880px)")]: { ... }`.
export const HUB_PAGE_CONTAINER = "hub-page";

export const hubPageQuery = (condition) =>
  `@container ${HUB_PAGE_CONTAINER} ${condition}`;

// The frame every Hub page uses: an optional back link, a title with one line
// of description, at most one action group, then the content; above them, while
// the Hub is paused, what waits and what still works. It matches the
// host's list pages and the other Omega tabs (p: 2, the whole width, m2 title,
// s1 description). No page sets its own width or padding, so the tab row and
// Publish stay put from one tab to the next.
export default function HubFrame({
  title,
  documentTitle,
  description,
  action,
  back,
  nav,
  children,
  testId,
}) {
  const isPaused = useIsProductPaused();
  const pageTitle =
    documentTitle || (typeof title === "string" ? title : "Hub");
  return (
    <Box
      data-testid={testId}
      sx={{
        flex: 1,
        minWidth: 0,
        width: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 2,
        p: 2,
        containerType: "inline-size",
        containerName: HUB_PAGE_CONTAINER,
      }}
    >
      <Helmet>
        <title>{`${pageTitle} · Omega Hub`}</title>
      </Helmet>
      {nav}
      {isPaused && <HubPausedNotice />}
      {(title || back) && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
          {back && (
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <OmegaBackLink href={back.href} label={back.label} />
              {!nav && <HubPreviewBadge />}
            </Box>
          )}
          {title && (
            <Box
              sx={{
                display: "flex",
                alignItems: { xs: "flex-start", sm: "center" },
                justifyContent: "space-between",
                flexDirection: { xs: "column", sm: "row" },
                gap: 1.5,
              }}
            >
              <Box sx={{ minWidth: 0 }}>
                <Typography
                  component="h1"
                  typography="m2"
                  fontWeight="fontWeightSemiBold"
                  color="text.primary"
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {title}
                </Typography>
                {description && (
                  <Typography
                    typography="s1"
                    color="text.secondary"
                    sx={{ mt: 0.25 }}
                  >
                    {description}
                  </Typography>
                )}
              </Box>
              {action && (
                <Box
                  sx={{
                    display: "flex",
                    gap: 1,
                    flexWrap: "wrap",
                    flexShrink: 0,
                  }}
                >
                  {action}
                </Box>
              )}
            </Box>
          )}
        </Box>
      )}
      {children}
    </Box>
  );
}

HubFrame.propTypes = {
  title: PropTypes.node,
  documentTitle: PropTypes.string,
  description: PropTypes.node,
  action: PropTypes.node,
  back: PropTypes.shape({ href: PropTypes.string, label: PropTypes.string }),
  nav: PropTypes.node,
  children: PropTypes.node,
  testId: PropTypes.string,
};
