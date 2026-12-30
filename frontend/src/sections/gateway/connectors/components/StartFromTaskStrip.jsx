import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import { matchesTaskIntent, TASK_INTENTS } from "../task-intents";

const FOCUS_SX = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: 2,
};

export default function StartFromTaskStrip({
  apps,
  activeIntent,
  onSelectIntent,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const intentsWithCounts = useMemo(
    () =>
      TASK_INTENTS.map((intent) => ({
        ...intent,
        count: (apps || []).filter((app) => matchesTaskIntent(app, intent.id))
          .length,
      })).filter((intent) => intent.count > 0 || activeIntent === intent.id),
    [apps, activeIntent],
  );

  if (intentsWithCounts.length === 0) return null;

  return (
    <Box
      component="section"
      aria-label="Start from a task"
      data-testid="start-from-task-strip"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
        }}
      >
        <Typography
          component="h2"
          typography="s3"
          fontWeight="fontWeightMedium"
          color="text.secondary"
        >
          Start from a task
        </Typography>
        {activeIntent && (
          <ButtonBase
            type="button"
            data-testid="clear-task-intent-btn"
            onClick={() => onSelectIntent(null)}
            sx={{
              typography: "s3",
              color: "text.link",
              borderRadius: 0.75,
              px: 0.75,
              py: 0.25,
              "&:hover": { textDecoration: "underline" },
              "&:focus-visible": FOCUS_SX,
            }}
          >
            Clear task
          </ButtonBase>
        )}
      </Box>

      <Box
        role="group"
        aria-label="Task intents"
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 0.75,
          minWidth: 0,
        }}
      >
        {intentsWithCounts.map((intent) => {
          const selected = activeIntent === intent.id;
          return (
            <ButtonBase
              key={intent.id}
              type="button"
              aria-pressed={selected}
              data-testid={`task-intent-${intent.id}`}
              onClick={() => onSelectIntent(selected ? null : intent.id)}
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.75,
                px: 1.25,
                py: 0.625,
                borderRadius: 1.25,
                border: "1px solid",
                borderColor: selected ? "primary.main" : "divider",
                bgcolor: selected
                  ? alpha(theme.palette.primary.main, isDark ? 0.16 : 0.08)
                  : "background.paper",
                color: selected ? "primary.main" : "text.primary",
                textAlign: "left",
                maxWidth: "100%",
                transition:
                  "border-color 140ms ease, background-color 140ms ease, color 140ms ease",
                "&:hover": {
                  borderColor: selected ? "primary.main" : "border.strong",
                  bgcolor: selected
                    ? alpha(theme.palette.primary.main, isDark ? 0.2 : 0.11)
                    : "action.hover",
                },
                "&:focus-visible": FOCUS_SX,
              }}
            >
              <Iconify
                icon={intent.icon}
                width={15}
                sx={{
                  color: selected ? "primary.main" : "text.secondary",
                  flexShrink: 0,
                }}
              />
              <Box
                component="span"
                sx={{
                  display: "inline-flex",
                  alignItems: "baseline",
                  gap: 0.625,
                  minWidth: 0,
                }}
              >
                <Typography
                  component="span"
                  typography="s2"
                  fontWeight={selected ? 600 : 500}
                  color={selected ? "primary.main" : "text.primary"}
                  noWrap
                >
                  {intent.label}
                </Typography>
                <Typography
                  component="span"
                  typography="s3"
                  color="text.secondary"
                  noWrap
                  sx={{ display: { xs: "none", sm: "inline" } }}
                >
                  {intent.hint}
                </Typography>
              </Box>
            </ButtonBase>
          );
        })}
      </Box>
    </Box>
  );
}

StartFromTaskStrip.propTypes = {
  apps: PropTypes.array.isRequired,
  activeIntent: PropTypes.string,
  onSelectIntent: PropTypes.func.isRequired,
};
