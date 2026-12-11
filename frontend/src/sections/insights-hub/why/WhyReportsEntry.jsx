import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import { formatWhen, questionOf, snapshotNotes, windowText } from "./whyApi";
import {
  runBadge,
  truthNote,
  useWhyExplanations,
  useWhyInHub,
} from "./whyList";

// Where Reports leads to change explanations, in the Insights hub with the
// whyExplainer flag on: the "Why did a number change?" template in the rail
// and in New report, and the rail's CHANGE EXPLANATIONS section. Outside
// the hub, or with the flag off, each renders nothing and reads nothing.

export const WHY_TEMPLATE_TITLE = "Why did a number change?";
export const WHY_TEMPLATE_TIP =
  "What changed this week: each number that moved, what led to it and how sure we are";
export const WHY_TEMPLATE_ICON = "solar:chart-2-linear";
// The rail shows the newest few; its link opens the list page, which shows
// the newest LIST_CAP the server lists.
export const RAIL_LIMIT = 5;

/**
 * The template row in the rail's "Start from a template", as a link. Its
 * tooltip says what the list holds; describeChild keeps the title as the
 * text the link is named by.
 */
export function WhyTemplateRow({ sx }) {
  const { on, projectId } = useWhyInHub();
  if (!on) return null;
  return (
    <Tooltip title={WHY_TEMPLATE_TIP} describeChild>
      <Stack
        direction="row"
        spacing={1.25}
        alignItems="center"
        component={RouterLink}
        to={paths.dashboard.insightsHub.whyList(projectId)}
        data-testid="why-template"
        sx={{ ...sx, textDecoration: "none" }}
      >
        <Iconify
          icon={WHY_TEMPLATE_ICON}
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography variant="s1">{WHY_TEMPLATE_TITLE}</Typography>
      </Stack>
    </Tooltip>
  );
}

WhyTemplateRow.propTypes = { sx: PropTypes.object };

/**
 * The same template in New report, beside the lenses: it is not a lens,
 * so it opens the list of change explanations instead of a report. Like
 * the form around it, it is disabled while a report is starting.
 */
export function WhyTemplateOption({ disabled = false }) {
  const { on, projectId } = useWhyInHub();
  if (!on) return null;
  return (
    <Button
      component={RouterLink}
      to={paths.dashboard.insightsHub.whyList(projectId)}
      variant="text"
      color="inherit"
      size="small"
      disabled={disabled}
      startIcon={<Iconify icon={WHY_TEMPLATE_ICON} width={16} />}
      data-testid="why-template"
      sx={{ alignSelf: "flex-start" }}
    >
      {WHY_TEMPLATE_TITLE}
    </Button>
  );
}

WhyTemplateOption.propTypes = { disabled: PropTypes.bool };

// The rail's caption: when the explanation was saved, as date and time
// without "Saved". "Saved …" and "Numbers as of …" go in the row's
// tooltip. Without a saved time, the as-of date stands in. Null with
// neither.
function railCaption(row) {
  const saved = formatWhen(row.created_at);
  const asOf = snapshotNotes(row).find((note) => note.key === "snapshot");
  if (!saved && !asOf) return null;
  const tip = [saved && `Saved ${saved}`, asOf?.text].filter(Boolean);
  return {
    text: saved || asOf.text.replace(/^Numbers as of /, ""),
    tip: tip.join(" · "),
  };
}

function RailRow({ row, projectId }) {
  const badge = runBadge(row);
  const truth = badge ? null : truthNote(row);
  const caption = railCaption(row);
  const span = windowText(row.window);
  const link = (
    <Box
      component={RouterLink}
      to={paths.dashboard.insightsHub.why(projectId, String(row.id))}
      data-testid="why-rail-row"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.25,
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
      <Typography variant="s1" noWrap>
        {questionOf(row)}
      </Typography>
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={0.75}
        rowGap={0.25}
        sx={{ minWidth: 0 }}
      >
        {span && (
          <Typography
            variant="s3"
            noWrap
            data-testid="why-rail-window"
            sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
          >
            {span}
          </Typography>
        )}
        {badge && (
          <StatusBadge
            status={badge.status}
            label={badge.label}
            variant="dot"
          />
        )}
        {/* Whether the change has held: one chip, never beside a run's
            state. */}
        {truth?.key === "recovered" && (
          <StatusBadge
            status="resolved"
            label={truth.text}
            size="sm"
            data-testid="why-rail-recovered"
          />
        )}
        {truth?.key === "still_true" && (
          <StatusBadge
            role="neutral"
            variant="badge"
            size="sm"
            dot={false}
            label={truth.text}
            data-testid="why-rail-still-true"
          />
        )}
        {caption && (
          <Typography
            variant="s3"
            noWrap
            data-testid="why-rail-saved"
            sx={{
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {caption.text}
          </Typography>
        )}
      </Stack>
    </Box>
  );
  // The caption's tooltip sits on the link, so keyboard focus shows it too;
  // describeChild keeps the link named by its own text.
  return caption ? (
    <Tooltip title={caption.tip} describeChild>
      {link}
    </Tooltip>
  ) : (
    link
  );
}

RailRow.propTypes = {
  row: PropTypes.object.isRequired,
  projectId: PropTypes.string,
};

/**
 * The rail's CHANGE EXPLANATIONS: the project's newest saved explanations
 * and a link to the list page. Nothing while they load, when there are none,
 * or when the read fails; the list page says which.
 */
export function WhyRailSection() {
  const { on, projectId } = useWhyInHub();
  const query = useWhyExplanations(projectId, { enabled: on });
  if (!on) return null;
  const rows = (Array.isArray(query.data) ? query.data : []).filter(
    (row) => row && row.id !== undefined && row.id !== null && row.id !== "",
  );
  if (rows.length === 0) return null;
  return (
    <Box
      component="section"
      aria-labelledby="why-rail-title"
      data-testid="why-rail-section"
    >
      <Stack
        direction="row"
        alignItems="baseline"
        justifyContent="space-between"
        sx={{ mb: 0.5 }}
      >
        <Typography
          id="why-rail-title"
          variant="s3"
          component="h2"
          sx={{ display: "block", fontWeight: 500, color: "text.secondary" }}
        >
          Change explanations
        </Typography>
        <Button
          component={RouterLink}
          to={paths.dashboard.insightsHub.whyList(projectId)}
          variant="text"
          color="inherit"
          size="small"
          aria-label="Open list of change explanations"
          sx={{ minWidth: 0, px: 0.5 }}
        >
          Open list
        </Button>
      </Stack>
      <Stack spacing={0.25}>
        {rows.slice(0, RAIL_LIMIT).map((row) => (
          <RailRow key={String(row.id)} row={row} projectId={projectId} />
        ))}
      </Stack>
    </Box>
  );
}
