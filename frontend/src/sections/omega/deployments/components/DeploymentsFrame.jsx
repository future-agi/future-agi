import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Tab from "@mui/material/Tab";
import Tabs from "@mui/material/Tabs";
import { Helmet } from "react-helmet-async";
import {
  Link as RouterLink,
  useInRouterContext,
  useLocation,
} from "react-router-dom";

import { dsRadius, dsTypography } from "src/theme/ds-tokens";

import OmegaBackLink from "../../shell/OmegaBackLink";

const DEPLOYMENTS_ROOT = "/dashboard/deployments";
const AGENTS_ROOT = `${DEPLOYMENTS_ROOT}/agents`;

const isAgentsPath = (pathname) =>
  pathname === AGENTS_ROOT || pathname.startsWith(`${AGENTS_ROOT}/`);

// Deployments | Agents, only on the two list tabs (never detail, new, secrets).
function SectionTabs() {
  const { pathname } = useLocation();
  const agents = isAgentsPath(pathname);
  if (!agents && pathname.replace(/\/+$/, "") !== DEPLOYMENTS_ROOT) return null;
  return (
    <Box sx={{ borderBottom: "1px solid", borderColor: "divider", mt: 1 }}>
      <Tabs
        sx={{ boxShadow: "none" }}
        value={agents ? AGENTS_ROOT : DEPLOYMENTS_ROOT}
        aria-label="Deployments sections"
      >
        <Tab
          label="Deployments"
          value={DEPLOYMENTS_ROOT}
          component={RouterLink}
          to={DEPLOYMENTS_ROOT}
          disableRipple
        />
        <Tab
          label="Agents"
          value={AGENTS_ROOT}
          component={RouterLink}
          to={AGENTS_ROOT}
          disableRipple
        />
      </Tabs>
    </Box>
  );
}

// Future AGI Design System page frame for Deployments & Agent Registry:
// optional back link, 15/22 semibold title with optional count pill, tertiary
// description, action bar, and hairline section tabs.
export default function DeploymentsFrame({
  title,
  badge,
  documentTitle,
  description,
  meta,
  action,
  back,
  children,
  testId,
}) {
  const inRouter = useInRouterContext();
  return (
    <Box
      data-testid={testId}
      sx={{
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        p: 2,
      }}
    >
      <Helmet>
        <title>
          {documentTitle || (typeof title === "string" ? title : "Deployments")}
        </title>
      </Helmet>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
        {back && <OmegaBackLink href={back.href} label={back.label} />}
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
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ flexWrap: "wrap" }}
            >
              <Typography
                component="h1"
                sx={{
                  ...dsTypography.title_sm,
                  color: "text.primary",
                  overflowWrap: "anywhere",
                }}
              >
                {title}
              </Typography>
              {badge !== undefined && badge !== null && (
                <Box
                  component="span"
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    px: 0.75,
                    height: 20,
                    borderRadius: `${dsRadius.sm}px`,
                    bgcolor: "background.muted",
                    color: "text.secondary",
                    ...dsTypography.label_sm,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {badge}
                </Box>
              )}
            </Stack>
            {description && (
              <Typography typography="s1" color="text.tertiary" sx={{ mt: 0.25 }}>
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
              sx={{ flexShrink: 0, display: "flex", flexWrap: "wrap", gap: 1 }}
            >
              {action}
            </Box>
          )}
        </Box>
        {inRouter && <SectionTabs />}
      </Box>
      <Box
        sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}
      >
        {children}
      </Box>
    </Box>
  );
}

DeploymentsFrame.propTypes = {
  title: PropTypes.node.isRequired,
  badge: PropTypes.node,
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
