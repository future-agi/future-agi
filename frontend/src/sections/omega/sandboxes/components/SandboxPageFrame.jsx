import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import { Helmet } from "react-helmet-async";

import OmegaBackLink from "../../shell/OmegaBackLink";

// The same frame the shell gives every Omega tab (shell/OmegaPageFrame): an
// optional back link, a title with one line of description, at most one
// primary action, then the content. Kept local so this folder builds on its
// own; spacing matches the host list pages (p: 2), and the title is the
// design system's page title (m1 at 600, as src/components/page-header).
export default function SandboxPageFrame({
  title,
  documentTitle,
  description,
  meta,
  action,
  back,
  children,
  testId,
}) {
  return (
    <Box
      data-testid={testId}
      sx={{
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 2,
        p: 2,
      }}
    >
      <Helmet>
        <title>
          {documentTitle || (typeof title === "string" ? title : "Sandboxes")}
        </title>
      </Helmet>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
        {back && <OmegaBackLink href={back.href} label={back.label} />}
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            // The actions go below the title where the two don't fit in a row.
            flexWrap: "wrap",
            gap: 1.5,
          }}
        >
          <Box sx={{ minWidth: 0, flex: "1 1 280px" }}>
            <Typography
              component="h1"
              variant="m1"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {title}
            </Typography>
            {description && (
              <Typography typography="s1" color="text.secondary">
                {description}
              </Typography>
            )}
            {meta && (
              <Box
                sx={{
                  mt: 0.75,
                  display: "flex",
                  flexWrap: "wrap",
                  alignItems: "center",
                  gap: 1,
                }}
              >
                {meta}
              </Box>
            )}
          </Box>
          {action && (
            <Box
              data-testid="sandbox-page-actions"
              sx={{
                minWidth: 0,
                maxWidth: "100%",
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: 1,
              }}
            >
              {action}
            </Box>
          )}
        </Box>
      </Box>
      <Box
        sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}
      >
        {children}
      </Box>
    </Box>
  );
}

SandboxPageFrame.propTypes = {
  title: PropTypes.node.isRequired,
  documentTitle: PropTypes.string,
  description: PropTypes.node,
  meta: PropTypes.node,
  action: PropTypes.node,
  back: PropTypes.shape({
    href: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
  }),
  children: PropTypes.node,
  testId: PropTypes.string,
};
