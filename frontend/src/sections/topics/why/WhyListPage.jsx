import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  Navigate,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { HUB_TABS } from "src/sections/insights-hub/insightsHubLinks";
import { errorStatus } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import ReleaseMarkerDrawer from "./ReleaseMarkerDrawer";
import WhyDelta from "./WhyDelta";
import WhySaveDialog from "./WhySaveDialog";
import { changeWindow, useChangeCount } from "./useChangeCount";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import {
  LANE_ICON,
  isFinalError,
  questionOf,
  snapshotNotes,
  verdictCause,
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
  subjectHint,
  truthNote,
  useWhyExplanations,
} from "./whyList";
import {
  ALL_CHANGES_DAYS,
  cardDelta,
  cardTitle,
  changeRow,
  countLine,
  eventRoles,
  sparkModel,
  unnamedChanges,
  useRecentChanges,
  useSnapshots,
} from "./whatChanged";

// /dashboard/insights/:observeId/reports/why, "What changed this week": a
// project's saved explanations. Each change card shows the number it
// explains with its change, its line and its cause; the changes no
// explanation names sit under "Not explained"; noise is grey. The header
// has "⋯" (All changes, and Explain a number, which starts a new
// explanation) and "Add marker", which shows how to record a release. With
// nothing listed, the empty state's own button starts an explanation.
//
// ?state=loading|error|empty previews those states; any other value is
// ignored.

const PREVIEWS = ["loading", "error", "empty"];

const PAGE_TITLE = "What changed this week";
const GONE = "This project doesn't exist or you don't have access";
const NOT_LICENSED = "Insights is not in your organization's plan or license";
const LOAD_FAILED = "Could not load change explanations";
const NO_CHANGES = "No changes found this week";
// With changes this week, or none known, the empty state says only that
// nothing is saved.
const NOTHING_SAVED = "No explanations saved yet";
const SPARK_HEIGHT = 120;
const SPARK_WIDTH = 300;
const FAMILY_ICON = {
  agent: LANE_ICON.agent,
  users: LANE_ICON.traffic,
  measurement: LANE_ICON.eval,
};
const WEEKLY_ORIGIN = { from: "weekly-changes" };
const FALLBACK_ICON = "solar:notes-linear";

// The state a link to an explanation passes on: opened from this list, and
// what it is about, which the page names while it loads.
function weeklyState(row) {
  const subject = subjectHint(row);
  return subject ? { ...WEEKLY_ORIGIN, subject } : WEEKLY_ORIGIN;
}

// A saved explanation's mark beside its title: kept in this list past the
// newest ones. The row is a link, so the mark is named, not hovered. The
// name and tooltip sit on a span around the icon, so the mark keeps them
// before the icon has loaded, or if it never does.
function SavedMark() {
  return (
    <Tooltip title="Saved">
      <Box
        component="span"
        role="img"
        aria-label="Saved"
        data-testid="why-row-saved"
        sx={{
          display: "inline-flex",
          flexShrink: 0,
          color: "text.secondary",
        }}
      >
        <Iconify icon="solar:bookmark-bold" width={14} aria-hidden />
      </Box>
    </Tooltip>
  );
}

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
 * "Explain a number", the empty state's button: it starts a new
 * explanation. A Viewer can read explanations but not start one, so for
 * them the button is disabled and says why.
 */
function SaveButton({ onClick, label = "Explain a number" }) {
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
      {label}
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

SaveButton.propTypes = {
  onClick: PropTypes.func.isRequired,
  label: PropTypes.string,
};

function Frame({ observeId, line, action, children }) {
  const { state } = useLocation();
  const navigate = useNavigate();
  const { inHub, hasReports } = useInsightsHub();
  // Only a direct internal handoff has an origin. Pop history rather than
  // copying the source URL, which can contain private Observe filter text.
  const source = state?.sourceProjectId === observeId ? state?.from : null;
  const origin =
    source === "observe" ? "Observe" : source === "error-feed" ? "issue" : null;
  // Otherwise the list sits under the hub's Reports tab, so its way back is
  // Reports; a project with no Reports tab goes back to Topics.
  const home =
    inHub && hasReports
      ? {
          label: "Reports",
          to: paths.dashboard.insightsHub.tab(observeId, HUB_TABS.REPORTS),
        }
      : {
          label: "Topics",
          to: paths.dashboard.insightsHub.overview(observeId),
        };
  return (
    <Box
      sx={{ px: { xs: 2, md: 3 }, pt: 2, pb: 5, maxWidth: 2400, mx: "auto" }}
    >
      <Button
        {...(origin
          ? { onClick: () => navigate(-1) }
          : { component: RouterLink, to: home.to })}
        size="small"
        aria-label={`Back to ${origin || home.label}`}
        color="inherit"
        startIcon={<Iconify icon="solar:arrow-left-linear" width={14} />}
        sx={{ px: 0, color: "text.secondary" }}
      >
        {origin || home.label}
      </Button>
      {origin && (
        <Typography
          component="span"
          variant="s1"
          color="text.secondary"
          sx={{ ml: 1.5 }}
        >
          {source === "error-feed"
            ? "Whole project · Issue filters do not apply"
            : "Whole project · Observe filters do not apply"}
        </Typography>
      )}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1.5}
        sx={{ mt: 0.5, mb: 2.5, minWidth: 0 }}
      >
        <Stack gap={0.5} sx={{ minWidth: 0, flex: "1 1 240px" }}>
          <Typography variant="m1" component="h2" sx={{ fontWeight: 600 }}>
            {PAGE_TITLE}
          </Typography>
          {line && (
            <Typography
              variant="s1"
              data-testid="why-list-count"
              sx={{
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {line}
            </Typography>
          )}
        </Stack>
        {action}
      </Stack>
      {children}
    </Box>
  );
}

Frame.propTypes = {
  observeId: PropTypes.string,
  line: PropTypes.string,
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
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ minWidth: 0 }}
    >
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

// A run still working, or failed: a row, with its state at the end.
function ExplanationRow({ row, observeId }) {
  const eyebrow = familyWord(row);
  const line = rowLine(row);
  const span = windowText(row.window);
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.why(observeId, String(row.id))}
        state={weeklyState(row)}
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
          <Stack
            direction="row"
            alignItems="center"
            gap={0.75}
            sx={{ minWidth: 0 }}
          >
            <Typography
              variant="s1"
              component="div"
              noWrap
              sx={{ fontWeight: 500, color: "text.primary", minWidth: 0 }}
            >
              {questionOf(row)}
            </Typography>
            {row.saved_at && <SavedMark />}
          </Stack>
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
};

// The line of the series, with the changed stretch in the status colour of
// the change (red when worse, green when better). A grey card stays grey.
function Spark({ result, worse, grey }) {
  const theme = useTheme();
  const model = sparkModel(result);
  if (!model) return null;
  const pad = 4;
  const xOf = (p) => (p.x * SPARK_WIDTH).toFixed(1);
  const yOf = (p) => (pad + p.y * (SPARK_HEIGHT - 2 * pad)).toFixed(1);
  // A day with no point has no value: the line breaks there and starts
  // again after it.
  const path = (points) =>
    points
      .map((p, i) => {
        if (p.y === null) return "";
        const move = i === 0 || points[i - 1].y === null;
        return `${move ? "M" : "L"}${xOf(p)},${yOf(p)}`;
      })
      .filter(Boolean)
      .join(" ");
  const from = grey ? null : model.from;
  const changed =
    from !== null && from < model.points.length - 1
      ? model.points.slice(from)
      : null;
  const last = model.points[model.points.length - 1];
  const before = changed ? model.points.slice(0, from + 1) : model.points;
  const hot =
    worse === false
      ? theme.palette.status.success.solid
      : worse === true
        ? theme.palette.status.danger.solid
        : theme.palette.text.primary;
  const line = {
    fill: "none",
    strokeWidth: 2,
    strokeLinecap: "round",
    strokeLinejoin: "round",
    vectorEffect: "non-scaling-stroke",
  };
  return (
    <Box
      component="svg"
      viewBox={`0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}`}
      preserveAspectRatio="none"
      aria-hidden="true"
      data-testid="why-card-spark"
      sx={{
        display: "block",
        width: 1,
        height: SPARK_HEIGHT,
        overflow: "visible",
      }}
    >
      {changed && model.onsetX !== null && (
        <line
          data-testid="why-card-onset"
          x1={model.onsetX * SPARK_WIDTH}
          x2={model.onsetX * SPARK_WIDTH}
          y1={0}
          y2={SPARK_HEIGHT}
          stroke={theme.palette.text.disabled}
          strokeDasharray="3 3"
          vectorEffect="non-scaling-stroke"
        />
      )}
      {before.length > 1 && (
        <path d={path(before)} stroke={theme.palette.text.disabled} {...line} />
      )}
      {changed && (
        <path
          d={path(changed)}
          stroke={hot}
          data-testid="why-card-spark-change"
          {...line}
        />
      )}
      <circle
        cx={xOf(last)}
        cy={yOf(last)}
        r={2.75}
        fill={changed ? hot : theme.palette.text.disabled}
      />
    </Box>
  );
}

Spark.propTypes = {
  result: PropTypes.object,
  worse: PropTypes.bool,
  grey: PropTypes.bool,
};

// The change once, as numbers: "61% ↓31". Colour on the change only.
function CardDelta({ delta, grey }) {
  return (
    <Typography
      component="span"
      variant="s1"
      noWrap
      data-testid="why-card-delta"
      sx={{
        flexShrink: 0,
        fontVariantNumeric: "tabular-nums",
        fontWeight: 600,
      }}
    >
      {delta.value}{" "}
      <WhyDelta change={delta.change} worse={grey ? null : delta.worse} />
    </Typography>
  );
}

CardDelta.propTypes = {
  delta: PropTypes.shape({
    value: PropTypes.string.isRequired,
    change: PropTypes.string.isRequired,
    worse: PropTypes.bool,
  }).isRequired,
  grey: PropTypes.bool,
};

/**
 * A completed explanation as a card: the family, the number it explains
 * with the change once, the series with the changed stretch coloured (once
 * its snapshot is read), its cause ("Cause Prompt v2.4", else the answer
 * line), and how sure. A noise card is grey.
 */
const ExplanationCard = React.memo(function ExplanationCard({
  row,
  snapshot,
  observeId,
  group,
}) {
  const grey = row.family === "noise";
  const eyebrow = familyWord(row);
  const line = rowLine(row, group);
  const span = windowText(row.window);
  const delta = snapshot ? cardDelta(snapshot) : null;
  // The number by the name its page asks about; the change itself is the
  // delta beside it. The card is a link, so the title has no tooltip.
  const title = cardTitle(snapshot ?? row);
  // Once the snapshot is read, a cause in the strip's words.
  const cause = snapshot ? verdictCause(snapshot.result) : null;
  return (
    <Box component="li" sx={{ listStyle: "none", minWidth: 0 }}>
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.why(observeId, String(row.id))}
        state={weeklyState(snapshot ?? row)}
        data-testid="why-list-row"
        data-grey={grey ? "true" : undefined}
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          height: 1,
          p: 2,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: grey ? "background.muted" : "background.paper",
          color: "inherit",
          textDecoration: "none",
          "&:hover": {
            borderColor: "text.disabled",
            bgcolor: "action.hover",
          },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        {(eyebrow || span) && (
          <Stack direction="row" alignItems="center" gap={0.75}>
            {eyebrow && (
              <>
                <Iconify
                  icon={FAMILY_ICON[row.family] ?? FALLBACK_ICON}
                  width={14}
                  sx={{ flexShrink: 0, color: "text.tertiary" }}
                />
                <Typography
                  variant="s1"
                  component="div"
                  noWrap
                  data-testid="why-row-family"
                  sx={{ color: "text.secondary" }}
                >
                  {eyebrow}
                </Typography>
              </>
            )}
            {span && (
              <Typography
                variant="s3"
                component="span"
                data-testid="why-row-window"
                sx={{
                  ml: "auto",
                  flexShrink: 0,
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {span}
              </Typography>
            )}
          </Stack>
        )}
        <Stack
          direction="row"
          alignItems="baseline"
          gap={1}
          sx={{ minWidth: 0 }}
        >
          <Typography
            variant="s1"
            component="div"
            data-testid="why-card-title"
            sx={{
              flex: "0 1 auto",
              minWidth: 0,
              fontWeight: 600,
              overflowWrap: "anywhere",
              display: "-webkit-box",
              WebkitBoxOrient: "vertical",
              WebkitLineClamp: 2,
              overflow: "hidden",
              color: grey ? "text.secondary" : "text.primary",
            }}
          >
            {title}
          </Typography>
          {row.saved_at && <SavedMark />}
          {delta && <CardDelta delta={delta} grey={grey} />}
        </Stack>
        {snapshot && (
          <Spark
            result={snapshot.result}
            worse={delta ? delta.worse : null}
            grey={grey}
          />
        )}
        <Stack gap={0.75} sx={{ mt: "auto", minWidth: 0 }}>
          {(cause || line) && (
            <Stack direction="row" alignItems="center" gap={1}>
              <Typography
                variant="s1"
                component="span"
                noWrap
                data-testid="why-row-line"
                sx={{ color: "text.secondary", minWidth: 0 }}
              >
                {cause ? (
                  <>
                    <Box
                      component="span"
                      data-testid="why-row-cause-role"
                      sx={{ color: "text.tertiary" }}
                    >
                      {cause.role}
                    </Box>{" "}
                    <Box
                      component="span"
                      sx={{ color: "text.primary", fontWeight: 500 }}
                    >
                      {cause.name}
                    </Box>
                  </>
                ) : (
                  line
                )}
              </Typography>
              <Iconify
                icon="solar:alt-arrow-right-linear"
                width={14}
                sx={{ ml: "auto", flexShrink: 0, color: "text.tertiary" }}
              />
            </Stack>
          )}
          <RowEnd row={row} />
        </Stack>
      </Box>
    </Box>
  );
});

ExplanationCard.propTypes = {
  row: PropTypes.object.isRequired,
  snapshot: PropTypes.object,
  observeId: PropTypes.string,
  group: PropTypes.string,
};

// A change no explanation names, as a muted mini-card: its lane's icon, its
// name and its day, with the lane and where it was read in the tooltip.
function UnexplainedCard({ change }) {
  const tip = [change.laneLabel, change.origin].filter(Boolean).join(" · ");
  const card = (
    <Stack
      component="li"
      direction="row"
      alignItems="center"
      gap={0.75}
      tabIndex={tip ? 0 : undefined}
      data-testid="why-unexplained-card"
      sx={{
        listStyle: "none",
        minWidth: 0,
        px: 1.5,
        py: 1,
        bgcolor: "background.muted",
        borderRadius: "8px",
        color: "text.secondary",
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
        },
      }}
    >
      <Iconify
        icon={LANE_ICON[change.lane] ?? FALLBACK_ICON}
        width={14}
        sx={{ flexShrink: 0 }}
      />
      <Typography variant="s1" noWrap sx={{ minWidth: 0 }}>
        {change.label}
      </Typography>
      {change.day && (
        <Typography
          variant="s3"
          noWrap
          sx={{
            ml: "auto",
            flexShrink: 0,
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {change.day}
        </Typography>
      )}
    </Stack>
  );
  return tip ? (
    <Tooltip title={tip} describeChild>
      {card}
    </Tooltip>
  ) : (
    card
  );
}

UnexplainedCard.propTypes = { change: PropTypes.object.isRequired };

const GRID = {
  display: "grid",
  gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 308px), 1fr))",
  gap: 2,
  m: 0,
  p: 0,
};

function Group({ group, count, children }) {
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
        {count}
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
      {children}
    </Section>
  );
}

Group.propTypes = {
  group: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  children: PropTypes.node,
};

// One change in "All changes": its lane's icon, its name, its day, then its
// lane and role. A change an explanation names opens it.
function AllChangesRow({ change, observeId, onOpen, linkState = null }) {
  const role = [change.laneLabel, change.role].filter(Boolean).join(" · ");
  const linked = Boolean(change.explanationId);
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Box
        {...(linked
          ? {
              component: RouterLink,
              state: linkState?.(change.explanationId) ?? WEEKLY_ORIGIN,
              to: paths.dashboard.insightsHub.why(
                observeId,
                change.explanationId,
              ),
              onClick: onOpen,
            }
          : {})}
        data-testid="why-all-changes-row"
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 1,
          py: 0.75,
          mx: -1,
          borderRadius: 1,
          color: "text.primary",
          textDecoration: "none",
          ...(linked && {
            "&:hover": { bgcolor: "action.hover" },
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          }),
        }}
      >
        <Iconify
          icon={LANE_ICON[change.lane] ?? FALLBACK_ICON}
          width={14}
          sx={{ flexShrink: 0, color: "text.secondary" }}
        />
        <Typography variant="s1" noWrap sx={{ minWidth: 0 }}>
          {change.label}
        </Typography>
        {change.day && (
          <Typography
            variant="s3"
            noWrap
            sx={{
              flexShrink: 0,
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {change.day}
          </Typography>
        )}
        {role && (
          <Typography
            variant="s3"
            noWrap
            data-testid="why-all-changes-role"
            sx={{
              ml: "auto",
              flexShrink: 0,
              color: change.lead ? "text.primary" : "text.tertiary",
              fontWeight: change.lead ? 500 : 400,
            }}
          >
            {role}
          </Typography>
        )}
      </Box>
    </Box>
  );
}

AllChangesRow.propTypes = {
  change: PropTypes.object.isRequired,
  observeId: PropTypes.string,
  onOpen: PropTypes.func,
  /** The link state for an explanation's id. */
  linkState: PropTypes.func,
};

/**
 * "All changes": every change of the last two weeks in a popover, each with
 * its lane, its day and the role the explanation that names it gave it. A
 * named change opens that explanation. Its title names its span ("Last 14
 * days"), so it is not read as the week or as a card's days, and the days
 * it covers sit under it. Open while `anchorEl` is set.
 */
function AllChanges({
  changes,
  range,
  observeId,
  anchorEl,
  onClose,
  linkState = null,
}) {
  const titleId = useId();
  const days = windowText(range);
  return (
    <Popover
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-labelledby": titleId,
          sx: { width: 340, p: 1.5 },
        },
      }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography id={titleId} variant="m3" component="div" noWrap>
            {`All changes · Last ${ALL_CHANGES_DAYS} days`}
          </Typography>
          {days && (
            <Typography
              variant="s3"
              component="div"
              data-testid="why-all-changes-days"
              sx={{
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {days}
            </Typography>
          )}
        </Box>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Box
        component="ul"
        sx={{ m: 0, p: 0, maxHeight: 360, overflowY: "auto" }}
      >
        {changes.map((change) => (
          <AllChangesRow
            key={change.id}
            change={change}
            observeId={observeId}
            onOpen={onClose}
            linkState={linkState}
          />
        ))}
      </Box>
    </Popover>
  );
}

AllChanges.propTypes = {
  changes: PropTypes.array.isRequired,
  range: PropTypes.object,
  observeId: PropTypes.string,
  anchorEl: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  linkState: PropTypes.func,
};

// The ⋯ button carries a hairline border, so it reads as a button beside
// the outlined Add marker. The theme sets the rest.
const OUTLINED_ICON = { border: "1px solid", borderColor: "divider" };

/**
 * The header's "⋯": "All changes (N)", once the last two weeks' changes are
 * read and there are some, which opens them in a popover, then "Explain a
 * number" when `onExplain` is given, which starts a new explanation. A
 * Viewer can read explanations but not start one, so for them that item is
 * disabled and says why. Nothing with neither.
 */
function MoreMenu({
  changes,
  range,
  observeId,
  onExplain = null,
  linkState = null,
}) {
  const canRun = useCanStartRuns();
  const [menuAnchor, setMenuAnchor] = useState(null);
  // All changes opens from the ⋯ button, which outlives the closed menu.
  const [allAnchor, setAllAnchor] = useState(null);
  const listed = Array.isArray(changes) && changes.length > 0;
  if (!listed && !onExplain) return null;
  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        aria-haspopup="menu"
        aria-expanded={Boolean(menuAnchor)}
        onClick={(event) => setMenuAnchor(event.currentTarget)}
        data-testid="why-list-more"
        sx={OUTLINED_ICON}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        open={Boolean(menuAnchor)}
        anchorEl={menuAnchor}
        onClose={() => setMenuAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {listed && (
          <MenuItem
            aria-haspopup="dialog"
            data-testid="why-all-changes"
            onClick={() => {
              setAllAnchor(menuAnchor);
              setMenuAnchor(null);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:history-linear" width={16} />
            </ListItemIcon>
            {`All changes (${changes.length})`}
          </MenuItem>
        )}
        {onExplain && (
          <MenuItem
            disabled={!canRun}
            data-testid="why-explain"
            onClick={
              canRun
                ? () => {
                    setMenuAnchor(null);
                    onExplain();
                  }
                : undefined
            }
          >
            <ListItemIcon>
              <Iconify icon="solar:add-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary="Explain a number"
              secondary={canRun ? null : VIEWER_CANT_RUN}
            />
          </MenuItem>
        )}
      </Menu>
      {listed && (
        <AllChanges
          changes={changes}
          range={range}
          observeId={observeId}
          anchorEl={allAnchor}
          onClose={() => setAllAnchor(null)}
          linkState={linkState}
        />
      )}
    </>
  );
}

MoreMenu.propTypes = {
  changes: PropTypes.array,
  range: PropTypes.object,
  observeId: PropTypes.string,
  onExplain: PropTypes.func,
  linkState: PropTypes.func,
};

function NoChanges({ title = NO_CHANGES, action }) {
  return (
    <EmptyState icon="solar:chart-2-linear" title={title} action={action} />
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

NoChanges.propTypes = { title: PropTypes.string, action: PropTypes.node };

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

export default function WhyListPage() {
  const { observeId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("state");
  const preview = PREVIEWS.includes(requested) ? requested : null;
  const flag = useWhyExplainerFlag();
  const { isCloud } = useDeploymentMode();
  const [saving, setSaving] = useState(false);
  // The release marker drawer: null until first opened, so it is mounted
  // only once asked for, then kept for its closing slide.
  const [marking, setMarking] = useState(null);
  const { currentWorkspaceId } = useWorkspace();
  const canCreate = useCanStartRuns();
  const fromTemplate = searchParams.get("new") === "1";
  // Previews and a flag that is off read nothing.
  const reading = flag.enabled && !preview;
  const query = useWhyExplanations(observeId, { enabled: reading });
  const { count: weekCount } = useChangeCount(reading ? observeId : null);
  const recent = useRecentChanges(observeId, { enabled: reading });
  const cached = Array.isArray(query.data);
  const status = query.isError ? errorStatus(query.error) : null;
  const refused = query.isError && isFinalError(status);
  const snapshots = useSnapshots(refused ? null : query.data, {
    enabled: reading && !refused,
  });

  if (!flag.ready) return <ContentSkeleton variant="page" label="Loading" />;
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;

  const week = changeWindow();
  const line = countLine(weekCount, week);
  const open = () => setSaving(true);
  const dialog = (
    <WhySaveDialog
      open={saving || (canCreate && fromTemplate && !refused && !preview)}
      projectId={observeId}
      onClose={() => {
        setSaving(false);
        if (fromTemplate) {
          const next = new URLSearchParams(searchParams);
          next.delete("new");
          setSearchParams(next, { replace: true });
        }
      }}
    />
  );
  const drawer =
    marking === null ? null : (
      <ReleaseMarkerDrawer
        open={marking}
        onClose={() => setMarking(false)}
        projectId={observeId}
        workspaceId={currentWorkspaceId ?? undefined}
      />
    );
  // How to record a release, so the next change in the Agent lane is named.
  const addMarker = (
    <Button
      variant="outlined"
      color="inherit"
      size="small"
      startIcon={<Iconify icon={LANE_ICON.agent} width={16} />}
      onClick={() => setMarking(true)}
      data-testid="why-add-marker"
    >
      Add marker
    </Button>
  );
  const frame = (content, { action = null, withLine = true } = {}) => (
    <Frame observeId={observeId} line={withLine ? line : ""} action={action}>
      {content}
      {dialog}
      {drawer}
    </Frame>
  );
  const loading = (
    <ContentSkeleton variant="page" label="Loading change explanations" />
  );
  const retry = () => query.refetch();
  // In an empty state the empty block's button is the primary.
  const emptyState = (title) => (
    <NoChanges
      title={title}
      action={<SaveButton onClick={open} label="Explain a number" />}
    />
  );

  if (preview === "loading") return frame(loading);
  if (preview === "error") {
    return frame(<ErrorState title={LOAD_FAILED} onRetry={retry} />, {
      withLine: false,
    });
  }
  if (preview === "empty") return frame(emptyState(NO_CHANGES));

  // A failed later read keeps the rows already shown, unless it says the
  // project or its plan is gone.
  if (query.isError && (!cached || isFinalError(status))) {
    if (status === 402) {
      return frame(
        <ErrorState
          title={NOT_LICENSED}
          action={isCloud ? undefined : <LicenseSettings />}
        />,
        { withLine: false },
      );
    }
    const gone = status === 404 || status === 403;
    return frame(
      <ErrorState
        title={gone ? GONE : LOAD_FAILED}
        onRetry={isFinalError(status) ? undefined : retry}
      />,
      { withLine: false },
    );
  }
  if (query.isPending && !query.data) return frame(loading);

  // Each change's role, from the snapshots read; until every one is read,
  // none is said to be named by no explanation.
  const roles = eventRoles(snapshots.list);
  const capped = cached && query.data.length >= LIST_CAP;
  // An older explanation missing from a capped or stale list could still
  // name one of these changes.
  const complete = snapshots.complete && !capped && !query.isError;
  const changes = recent.events
    ? recent.events.map((event) => changeRow(event, roles, complete))
    : null;
  const weekChanges = recent.events
    ? unnamedChanges(recent.events, roles, week.start)
    : [];
  const unnamed =
    complete && snapshots.list.length > 0
      ? weekChanges.map((event) => changeRow(event, roles, true))
      : [];
  // The header's actions: ⋯ (All changes, then Explain a number unless the
  // empty state offers it), and Add marker.
  // A change's explanation opens as its card does, named while it loads.
  const linkState = (explanationId) => {
    const id = String(explanationId);
    const row = (query.data ?? []).find((item) => String(item?.id) === id);
    const saved = snapshots.byId.get(id) ?? row;
    return saved ? weeklyState(saved) : WEEKLY_ORIGIN;
  };
  const actions = ({ explain = true } = {}) => (
    <Stack direction="row" flexWrap="wrap" alignItems="center" gap={1}>
      <MoreMenu
        changes={changes}
        range={recent.range}
        observeId={observeId}
        onExplain={explain ? open : null}
        linkState={linkState}
      />
      {addMarker}
    </Stack>
  );

  const stale = query.isError ? <StaleNote onRetry={retry} /> : null;
  const groups = groupExplanations(query.data, week.start, snapshots.byId);
  const sizeOf = (group) =>
    group === GROUP.UNEXPLAINED ? unnamed.length : groups[group].length;
  const shown = GROUP_ORDER.filter((group) => sizeOf(group) > 0);
  if (shown.length === 0) {
    // "No changes" only when the week's changes were read and there were
    // none.
    const quiet = recent.events !== null && weekChanges.length === 0;
    return frame(
      <>
        {stale}
        {emptyState(quiet ? NO_CHANGES : NOTHING_SAVED)}
      </>,
      { action: actions({ explain: false }) },
    );
  }

  const listOf = (group) => {
    if (group === GROUP.UNEXPLAINED) {
      return (
        <Box
          component="ul"
          sx={{
            ...GRID,
            gridTemplateColumns:
              "repeat(auto-fill, minmax(min(100%, 242px), 1fr))",
            gap: 1.5,
          }}
        >
          {unnamed.map((change) => (
            <UnexplainedCard key={change.id} change={change} />
          ))}
        </Box>
      );
    }
    if (group === GROUP.UNFINISHED) {
      return (
        <Box component="ul" sx={{ m: 0, p: 0 }}>
          {groups[group].map((row) => (
            <ExplanationRow
              key={String(row.id)}
              row={row}
              observeId={observeId}
            />
          ))}
        </Box>
      );
    }
    return (
      <Box component="ul" sx={GRID}>
        {groups[group].map((row) => (
          <ExplanationCard
            key={String(row.id)}
            row={row}
            snapshot={snapshots.byId.get(String(row.id)) ?? null}
            observeId={observeId}
            group={group}
          />
        ))}
      </Box>
    );
  };

  return frame(
    <>
      {stale}
      {capped && <CapNote />}
      {shown.map((group) => (
        <Group key={group} group={group} count={sizeOf(group)}>
          {listOf(group)}
        </Group>
      ))}
    </>,
    { action: actions() },
  );
}
