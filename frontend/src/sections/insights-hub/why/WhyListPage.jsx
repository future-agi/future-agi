import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  Navigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { errorStatus } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import { HUB_TABS, hubPath } from "../insightsHubLinks";
import WhySaveDialog from "./WhySaveDialog";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import {
  isFinalError,
  questionOf,
  snapshotNotes,
  windowText,
} from "./whyApi";
import {
  GROUP,
  GROUP_ORDER,
  GROUP_TITLE,
  LIST_CAP,
  familyWord,
  groupExplanations,
  rowChip,
  rowLine,
  runBadge,
  truthNote,
  useWhyExplanations,
} from "./whyList";

// /dashboard/insights/:observeId/reports/why: a project's saved change
// explanations, a page of the hub's Reports tab (which stays underlined),
// grouped by what each found. Its one primary action starts a new one.
//
// ?state=loading|error|empty previews those states; any other value is
// ignored.

const PREVIEWS = ["loading", "error", "empty"];

const GONE = "This project doesn't exist or you don't have access";
const NOT_LICENSED = "Insights is not in your organization's plan or license";
const LOAD_FAILED = "Could not load change explanations";

function LicenseSettings() {
  return (
    <Button
      component={RouterLink}
      to={paths.dashboard.settings.eeLicenses}
      variant="outlined"
      color="inherit"
      size="small"
    >
      License settings
    </Button>
  );
}

/**
 * "Save explanation". A Viewer can read explanations but not start one, so
 * for them the button is disabled and says why.
 */
function SaveButton({ onClick }) {
  const canRun = useCanStartRuns();
  const button = (
    <Button
      variant="contained"
      color="primary"
      size="small"
      startIcon={<Iconify icon="solar:add-linear" width={16} />}
      disabled={!canRun}
      onClick={canRun ? onClick : undefined}
    >
      Save explanation
    </Button>
  );
  if (canRun) return button;
  // describeChild: the reason describes the wrapper, and the button keeps
  // its own name.
  return (
    <Tooltip title={VIEWER_CANT_RUN} describeChild>
      <span tabIndex={0} data-testid="why-save-locked">
        {button}
      </span>
    </Tooltip>
  );
}

SaveButton.propTypes = { onClick: PropTypes.func.isRequired };

function Frame({ observeId, count, action, children }) {
  return (
    <Box sx={{ px: 2, pb: 3, maxWidth: 1152 }}>
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ mb: 1.5, minWidth: 0 }}
      >
        <Tooltip title="Back to Reports">
          <IconButton
            component={RouterLink}
            to={hubPath(observeId, HUB_TABS.REPORTS)}
            size="small"
            aria-label="Back to Reports"
          >
            <Iconify icon="solar:arrow-left-linear" />
          </IconButton>
        </Tooltip>
        <Typography variant="m1" component="h2" noWrap sx={{ minWidth: 0 }}>
          Change explanations
        </Typography>
        {count > 0 && (
          <Typography
            variant="s1"
            sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
          >
            {count}
          </Typography>
        )}
        {action && <Box sx={{ ml: "auto", flexShrink: 0 }}>{action}</Box>}
      </Stack>
      {children}
    </Box>
  );
}

Frame.propTypes = {
  observeId: PropTypes.string,
  count: PropTypes.number,
  action: PropTypes.node,
  children: PropTypes.node,
};

// How sure, as a chip, then the run's state, or whether the change has
// held and when the numbers are from, as small text. The row is a link, so
// nothing here has a tooltip of its own: the visible text is its name.
function RowEnd({ row }) {
  const chip = rowChip(row);
  const badge = runBadge(row);
  const truth = badge ? null : truthNote(row);
  const asOf = badge
    ? null
    : snapshotNotes(row).find((note) => note.key === "snapshot");
  return (
    <Stack direction="row" alignItems="center" gap={1} sx={{ flexShrink: 0 }}>
      {chip && (
        <StatusBadge
          role="neutral"
          variant="badge"
          size="sm"
          dot={false}
          label={chip}
          data-testid="why-row-confidence"
        />
      )}
      {badge && (
        <StatusBadge status={badge.status} label={badge.label} variant="dot" />
      )}
      {truth?.key === "recovered" && (
        <StatusBadge
          status="resolved"
          label={truth.text}
          size="sm"
          data-testid="why-row-recovered"
        />
      )}
      {truth?.key === "still_true" && (
        <Typography
          variant="s3"
          noWrap
          data-testid="why-row-still-true"
          sx={{ color: "text.secondary" }}
        >
          {truth.text}
        </Typography>
      )}
      {asOf && (
        <Typography
          variant="s3"
          noWrap
          data-testid="why-row-as-of"
          sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
        >
          {asOf.text}
        </Typography>
      )}
    </Stack>
  );
}

RowEnd.propTypes = { row: PropTypes.object.isRequired };

function ExplanationRow({ row, observeId, quiet }) {
  const eyebrow = familyWord(row);
  const line = rowLine(row);
  const span = windowText(row.window);
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.why(observeId, String(row.id))}
        data-testid="why-list-row"
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1.5,
          px: 1,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          color: "inherit",
          textDecoration: "none",
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {eyebrow && (
            <Typography
              variant="s3"
              component="div"
              noWrap
              data-testid="why-row-family"
              sx={{ color: "text.tertiary" }}
            >
              {eyebrow}
            </Typography>
          )}
          <Typography
            variant="s1"
            component="div"
            noWrap
            sx={{
              fontWeight: 500,
              color: quiet ? "text.secondary" : "text.primary",
            }}
          >
            {questionOf(row)}
          </Typography>
          {(line || span) && (
            <Typography
              variant="s3"
              component="div"
              noWrap
              sx={{ color: "text.secondary" }}
            >
              {line && <span data-testid="why-row-line">{line}</span>}
              {line && span && " · "}
              {span && (
                <Box
                  component="span"
                  data-testid="why-row-window"
                  sx={{
                    color: "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {span}
                </Box>
              )}
            </Typography>
          )}
        </Box>
        <RowEnd row={row} />
      </Box>
    </Box>
  );
}

ExplanationRow.propTypes = {
  row: PropTypes.object.isRequired,
  observeId: PropTypes.string,
  quiet: PropTypes.bool,
};

function Group({ group, rows, observeId }) {
  const id = `why-group-${group}`;
  // The shared Section's title is plain text, so the title carries the
  // level-3 heading, under the page's level-2 title.
  const title = (
    <Box
      component="span"
      sx={{ display: "inline-flex", alignItems: "baseline", gap: 1 }}
    >
      <span id={id} role="heading" aria-level={3}>
        {GROUP_TITLE[group]}
      </span>
      <Typography
        component="span"
        variant="s3"
        sx={{ color: "text.tertiary", fontVariantNumeric: "tabular-nums" }}
      >
        {rows.length}
      </Typography>
    </Box>
  );
  return (
    <Section
      component="section"
      aria-labelledby={id}
      data-testid={id}
      title={title}
      sx={{ mb: 3 }}
    >
      <Box component="ul" sx={{ m: 0, p: 0 }}>
        {rows.map((row) => (
          <ExplanationRow
            key={String(row.id)}
            row={row}
            observeId={observeId}
            quiet={group === GROUP.NOISE}
          />
        ))}
      </Box>
    </Section>
  );
}

Group.propTypes = {
  group: PropTypes.string.isRequired,
  rows: PropTypes.array.isRequired,
  observeId: PropTypes.string,
};

// A Viewer can't save one, so the empty state doesn't ask them to.
function NoExplanations({ action }) {
  const canRun = useCanStartRuns();
  return (
    <EmptyState
      icon="solar:chart-2-linear"
      title="No change explanations yet"
      description={
        canRun
          ? "Save one to see why a number moved."
          : "None saved in this project yet."
      }
      action={action}
    />
  );
}

// A later read failed: the rows shown are the last ones read.
function StaleNote({ onRetry }) {
  return (
    <Alert
      severity="warning"
      data-testid="why-list-stale"
      action={
        <Button color="inherit" size="small" onClick={onRetry}>
          Retry
        </Button>
      }
      sx={{ mb: 2 }}
    >
      Could not refresh this list
    </Alert>
  );
}

StaleNote.propTypes = { onRetry: PropTypes.func.isRequired };

// The server lists only the newest LIST_CAP, with no further pages, so a
// full list says older ones may be left out.
function CapNote() {
  return (
    <Typography
      variant="s3"
      component="p"
      data-testid="why-list-cap"
      sx={{ m: 0, mb: 2, color: "text.tertiary" }}
    >
      Showing the newest {LIST_CAP}
    </Typography>
  );
}

NoExplanations.propTypes = { action: PropTypes.node };

export default function WhyListPage() {
  const { observeId } = useParams();
  const [searchParams] = useSearchParams();
  const requested = searchParams.get("state");
  const preview = PREVIEWS.includes(requested) ? requested : null;
  const flag = useWhyExplainerFlag();
  const { isCloud } = useDeploymentMode();
  const [saving, setSaving] = useState(false);
  const query = useWhyExplanations(observeId, {
    enabled: flag.enabled && !preview,
  });

  if (!flag.ready) return <ContentSkeleton variant="page" label="Loading" />;
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;

  const save = <SaveButton onClick={() => setSaving(true)} />;
  const dialog = (
    <WhySaveDialog
      open={saving}
      projectId={observeId}
      onClose={() => setSaving(false)}
    />
  );
  const frame = (content, { count = 0, action = null } = {}) => (
    <Frame observeId={observeId} count={count} action={action}>
      {content}
      {dialog}
    </Frame>
  );
  const loading = (
    <ContentSkeleton variant="page" label="Loading change explanations" />
  );
  const retry = () => query.refetch();

  if (preview === "loading") return frame(loading);
  if (preview === "error") {
    return frame(<ErrorState title={LOAD_FAILED} onRetry={retry} />);
  }
  if (preview === "empty") return frame(<NoExplanations action={save} />);

  const cached = Array.isArray(query.data);
  const status = query.isError ? errorStatus(query.error) : null;
  // A failed later read keeps the rows already shown, unless it says the
  // project or its plan is gone.
  if (query.isError && (!cached || isFinalError(status))) {
    if (status === 402) {
      return frame(
        <ErrorState
          title={NOT_LICENSED}
          action={isCloud ? undefined : <LicenseSettings />}
        />,
      );
    }
    const gone = status === 404 || status === 403;
    return frame(
      <ErrorState
        title={gone ? GONE : LOAD_FAILED}
        onRetry={isFinalError(status) ? undefined : retry}
      />,
    );
  }
  if (query.isPending && !query.data) return frame(loading);

  const stale = query.isError ? <StaleNote onRetry={retry} /> : null;
  const groups = groupExplanations(query.data);
  const shown = GROUP_ORDER.filter((group) => groups[group].length > 0);
  // In a first-run empty state the empty block's button is the primary.
  if (shown.length === 0) {
    return frame(
      <>
        {stale}
        <NoExplanations action={save} />
      </>,
    );
  }

  const count = shown.reduce((sum, group) => sum + groups[group].length, 0);
  const capped = cached && query.data.length >= LIST_CAP;
  return frame(
    <>
      {stale}
      {capped && <CapNote />}
      {shown.map((group) => (
        <Group
          key={group}
          group={group}
          rows={groups[group]}
          observeId={observeId}
        />
      ))}
    </>,
    { count, action: save },
  );
}
