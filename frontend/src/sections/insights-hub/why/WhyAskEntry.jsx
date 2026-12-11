import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Chip, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { useInsightsHub } from "../hubContext";
import { WHY_TEMPLATE_ICON, WHY_TEMPLATE_TITLE } from "./WhyReportsEntry";
import { useWhyInHub } from "./whyList";

// Where Ask leads to change explanations, in the Insights hub with the
// whyExplainer flag on: a "Why did a number change?" chip among the
// composer's suggestions, and the same template in the rail. Both open the
// list of change explanations, a page of the Reports tab. Outside the hub,
// with the flag off, on a project with no Reports tab (voice), or without
// the Insights licence, each renders nothing.

export const WHY_TEMPLATE_TIP = "This project's saved change explanations";

// The list remembers it was opened from Ask.
const FROM_ASK = { from: "ask" };

/** `{ on, projectId }`: whether Ask shows a way to the list. */
function useWhyAskEntry() {
  const { on, projectId } = useWhyInHub();
  const { hasReports } = useInsightsHub();
  return { on: on && hasReports === true, projectId };
}

// The licence is read only once the entry could show, so Ask outside the
// hub reads nothing more. Hidden while it loads and when it is denied.
function Licensed({ children }) {
  const { allowed } = useFeatureAllowed(CAPABILITY.INSIGHTS);
  return allowed ? children : null;
}

Licensed.propTypes = { children: PropTypes.node };

/** The composer's suggestion chip; a link, not a question to add. */
export function WhyAskChip() {
  const { on, projectId } = useWhyAskEntry();
  if (!on) return null;
  return (
    <Licensed>
      <Tooltip title={WHY_TEMPLATE_TIP} describeChild>
        <Chip
          component={RouterLink}
          to={paths.dashboard.insightsHub.whyList(projectId)}
          state={FROM_ASK}
          clickable
          size="small"
          variant="outlined"
          icon={<Iconify icon={WHY_TEMPLATE_ICON} width={14} />}
          label={WHY_TEMPLATE_TITLE}
          data-testid="why-ask-chip"
          sx={{ maxWidth: "100%" }}
        />
      </Tooltip>
    </Licensed>
  );
}

/** The rail's "Start from a template", holding the one template. */
export function WhyAskTemplate({ sx }) {
  const { on, projectId } = useWhyAskEntry();
  if (!on) return null;
  return (
    <Licensed>
      <Box
        component="section"
        aria-labelledby="why-ask-template-title"
        data-testid="why-ask-template"
        sx={sx}
      >
        <Typography
          id="why-ask-template-title"
          variant="s3"
          color="text.secondary"
          component="h2"
          fontWeight="fontWeightMedium"
          sx={{ display: "block", mb: 0.5 }}
        >
          Start from a template
        </Typography>
        <Tooltip title={WHY_TEMPLATE_TIP} describeChild placement="right">
          <Stack
            direction="row"
            spacing={1.25}
            alignItems="center"
            component={RouterLink}
            to={paths.dashboard.insightsHub.whyList(projectId)}
            state={FROM_ASK}
            data-testid="why-template"
            sx={{
              px: 1,
              py: 0.75,
              mx: -1,
              borderRadius: 1,
              color: "text.primary",
              textDecoration: "none",
              "&:hover": { bgcolor: "action.hover" },
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "border.focus",
              },
            }}
          >
            <Iconify
              icon={WHY_TEMPLATE_ICON}
              width={16}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography variant="s1">{WHY_TEMPLATE_TITLE}</Typography>
          </Stack>
        </Tooltip>
      </Box>
    </Licensed>
  );
}

WhyAskTemplate.propTypes = { sx: PropTypes.object };
