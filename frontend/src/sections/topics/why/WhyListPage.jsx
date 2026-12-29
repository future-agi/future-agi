import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  Navigate,
  useLocation,
  useNavigate,
  useOutletContext,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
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
import { FAB_CLEARANCE_PB } from "src/sections/common/ux/useFabGutter";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import {
  HUB_TAB_LABELS,
  HUB_TABS,
  SIMULATOR_SOURCE,
} from "src/sections/insights-hub/insightsHubLinks";
import { errorStatus } from "src/sections/projects/requestErrors";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import AllChangesPopover from "./AllChangesPopover";
import PartialNote from "./PartialNote";
import ReleaseMarkerDrawer from "./ReleaseMarkerDrawer";
import WhyDelta from "./WhyDelta";
import WhySaveDialog from "./WhySaveDialog";
import { markChangesSeen } from "./whyEntry";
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
  CHANGES_COME_FROM,
  GROUP,
  GROUP_ORDER,
  GROUP_TIP,
  GROUP_TITLE,
  LIST_CAP,
  NO_CHANGES,
  UNSURE_WORD,
  familyWord,
  groupExplanations,
  hiddenRuns,
  noChangesTitle,
  rowChip,
  rowLine,
  runBadge,
  subjectHint,
  truthNote,
  useWhyExplanations,
} from "./whyList";
import {
  CHANGES_TITLE,
  NOT_EXPLAINED,
  allChangesWindow,
  cardDelta,
  cardTitle,
  changeRow,
  changesLine,
  daysLine,
  eventRoles,
  looseChanges,
  movedCount,
  noEffectChanges,
  sparkModel,
  useRecentChanges,
  useSnapshots,
} from "./whatChanged";

// /dashboard/insights/:observeId/reports/why, "What changed": a project's
// saved explanations and the changes of its last two weeks. Under the title,
// the count line ("11 changes · Nov 18 – Dec 1 · 3 moved a number"),
// whose count opens every change of the two weeks and whose last part is the
// Reports badge's own count. Each change card shows the number it explains
// with its change, its line and its cause. The changes that moved nothing are
// on the page too, once every saved explanation is read: the ones they ruled
// out under "No effect found", the rest under "Not tied to a number". With
// more explanations saved than the list holds, or one that cannot be read,
// only All changes names them. Noise is grey. The header's "⋯" holds All
// changes, Explain a number (which starts a new explanation) and Mark a
// change. With nothing listed, the empty state's own button starts an
// explanation.
//
// ?state=loading|error|empty previews those states; any other value is
// ignored.

const PREVIEWS = ["loading", "error", "empty"];

const GONE = "This project doesn't exist or you don't have access";
const NOT_LICENSED = "Insights is not in your organization's plan or license";
const LOAD_FAILED = "Could not load change explanations";
// With changes in those days, or none known, the empty state says only that
// nothing is saved.
const NOTHING_SAVED = "No explanations saved yet";
const SPARK_HEIGHT = 120;
const SPARK_WIDTH = 300;
const FAMILY_ICON = {
  agent: LANE_ICON.agent,
  users: LANE_ICON.traffic,
  measurement: LANE_ICON.eval,
  noise: "solar:graph-up-linear",
};
const WEEKLY_ORIGIN = { from: "weekly-changes" };
const FALLBACK_ICON = "solar:notes-linear";
const UNSURE_ICON = "solar:question-circle-linear";

// The state a link to an explanation passes on: opened from this list, and
// what it is about, which the page names while it loads. A list opened from
// Topics passes that on, as the design keeps where the explainer came from:
// the explanation keeps Topics highlighted and its first crumb is Topics.
function weeklyState(row, listState) {
  const origin =
    listState?.from === "topics" ? { from: "topics" } : WEEKLY_ORIGIN;
  const subject = subjectHint(row);
  return subject ? { ...origin, subject } : origin;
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
        <Iconify icon="solar:bookmark-bold" width={13} aria-hidden />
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
      startIcon={<Iconify icon="solar:add-linear" width={14} />}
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

function Frame({ observeId, line, action, titleTip = "", children }) {
  const { state } = useLocation();
  const navigate = useNavigate();
  const { inHub, hasReports } = useInsightsHub();
  // Only a direct internal handoff has an origin. Pop history rather than
  // copying the source URL, which can contain private Observe filter text.
  const source = state?.sourceProjectId === observeId ? state?.from : null;
  const origin =
    source === "observe" ? "Observe" : source === "error-feed" ? "issue" : null;
  // Otherwise the list sits under the hub's Insights tab, so its way back is
  // that tab; a project without it goes back to Topics.
  const home =
    inHub && hasReports
      ? {
          label: HUB_TAB_LABELS[HUB_TABS.REPORTS],
          to: paths.dashboard.insightsHub.tab(observeId, HUB_TABS.REPORTS),
        }
      : {
          label: "Topics",
          to: paths.dashboard.insightsHub.overview(observeId),
        };
  return (
    <Box
      sx={{
        px: { xs: 2, md: 3 },
        pt: 2,
        pb: FAB_CLEARANCE_PB,
        maxWidth: 2400,
        mx: "auto",
      }}
    >
      <Button
        {...(origin
          ? { onClick: () => navigate(-1) }
          : { component: RouterLink, to: home.to })}
        size="small"
        aria-label={`Back to ${origin || home.label}`}
        color="inherit"
        startIcon={<Iconify icon="solar:arrow-left-linear" width={13} />}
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
          {/* What the page holds, on hover, as the design's title says. */}
          <Tooltip
            title={titleTip ? <span>{titleTip}</span> : ""}
            placement="bottom-start"
          >
            <Typography
              variant="m1"
              component="h2"
              sx={{ fontWeight: 600, alignSelf: "flex-start" }}
            >
              {CHANGES_TITLE}
            </Typography>
          </Tooltip>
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
  /** The count line: text, or the count as a button and its days. */
  line: PropTypes.node,
  action: PropTypes.node,
  /** The title's tooltip: what each card is, the project and its days. */
  titleTip: PropTypes.string,
  children: PropTypes.node,
};

// How sure, as a chip, "Replayed" once a replay of the same conversations
// confirmed the cause, then the run's state, that its topic is no longer in
// the project, or whether the change has held and when the numbers are from,
// as small text. The row is a link, so
// nothing here has a tooltip of its own: the visible text is its name.
function RowEnd({ row, replayed = false, snapshot = null }) {
  const chip = rowChip(row, snapshot);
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
      {replayed && (
        <StatusBadge
          status="resolved"
          label="Replayed"
          size="sm"
          data-testid="why-row-replayed"
        />
      )}
      {badge && (
        <StatusBadge status={badge.status} label={badge.label} variant="dot" />
      )}
      {row.topic_gone && (
        <Typography
          variant="s3"
          noWrap
          data-testid="why-row-topic-gone"
          sx={{ color: "text.secondary" }}
        >
          Topic removed
        </Typography>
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

RowEnd.propTypes = {
  row: PropTypes.object.isRequired,
  /** A replay confirmed the cause (the snapshot's `replay_confirmed`). */
  replayed: PropTypes.bool,
  /** The explanation as read, with its re-score: how sure the page says. */
  snapshot: PropTypes.object,
};

// A run still working, or failed: a row, with its state at the end.
function ExplanationRow({ row, observeId }) {
  const { state: listState } = useLocation();
  const eyebrow = familyWord(row);
  const line = rowLine(row);
  const span = windowText(row.window);
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.why(observeId, String(row.id))}
        state={weeklyState(row, listState)}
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
  const { state: listState } = useLocation();
  const grey = row.family === "noise";
  const eyebrow = familyWord(row, snapshot);
  const icon =
    FAMILY_ICON[row.family] ??
    (eyebrow === UNSURE_WORD ? UNSURE_ICON : FALLBACK_ICON);
  const line = rowLine(row, group, snapshot);
  const span = windowText(row.window);
  const delta = snapshot ? cardDelta(snapshot) : null;
  // The number by the name its page asks about; the change itself is the
  // delta beside it. The full question is the title's tooltip.
  const title = cardTitle(snapshot ?? row);
  const question = questionOf(snapshot ?? row);
  // Once the snapshot is read, a cause in the strip's words.
  const cause = snapshot ? verdictCause(snapshot.result) : null;
  return (
    <Box component="li" sx={{ listStyle: "none", minWidth: 0 }}>
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.why(observeId, String(row.id))}
        state={weeklyState(snapshot ?? row, listState)}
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
                  icon={icon}
                  width={13}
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
          {/* The full question on hover, as the design's card has it. A
              node, so the link's text gets no native title of its own. */}
          <Tooltip
            title={
              question && question !== title ? <span>{question}</span> : ""
            }
            describeChild
            arrow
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
          </Tooltip>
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
            <Stack direction="row" alignItems="flex-start" gap={1}>
              {/* Two lines: a card with no tooltip must show all of
                  "Can't separate yet: 2 changes landed together". */}
              <Typography
                variant="s1"
                component="span"
                data-testid="why-row-line"
                sx={{
                  color: "text.secondary",
                  minWidth: 0,
                  overflowWrap: "anywhere",
                  display: "-webkit-box",
                  WebkitBoxOrient: "vertical",
                  WebkitLineClamp: 2,
                  overflow: "hidden",
                }}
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
              {/* The card opens its explanation, as the design's "See
                  why" says. */}
              <Stack
                direction="row"
                alignItems="center"
                gap={0.25}
                aria-hidden="true"
                sx={{ ml: "auto", flexShrink: 0, color: "text.tertiary" }}
              >
                <Typography variant="s1" component="span" noWrap>
                  See why
                </Typography>
                <Iconify icon="solar:alt-arrow-right-linear" width={13} />
              </Stack>
            </Stack>
          )}
          <RowEnd
            row={row}
            snapshot={snapshot}
            replayed={snapshot?.result?.replay_confirmed === true}
          />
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

// The tooltip's last words for a change explanations ruled out.
const NO_EFFECT_NOTE = "No measurable effect on the numbers explained";

// A change no explanation ties to a number, or one they ruled out, as a
// muted mini-card: its lane's icon, its name and its day, with the lane,
// where it was read, what an explanation found of it ("Came after") and, for
// a change ruled out, that it had no effect, in the tooltip.
function UnexplainedCard({
  change,
  note = "",
  testId = "why-unexplained-card",
}) {
  const found = change.role === NOT_EXPLAINED ? "" : change.role;
  const tip = [change.laneLabel, change.origin, note || found]
    .filter(Boolean)
    .join(" · ");
  const card = (
    <Stack
      component="li"
      direction="row"
      alignItems="center"
      gap={0.75}
      tabIndex={tip ? 0 : undefined}
      data-testid={testId}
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
        width={13}
        sx={{ flexShrink: 0 }}
      />
      {/* The whole name: two models' names cut to one line would lose the
          new one. */}
      <Typography
        variant="s1"
        sx={{ minWidth: 0, color: "text.primary", overflowWrap: "anywhere" }}
      >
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

UnexplainedCard.propTypes = {
  change: PropTypes.object.isRequired,
  note: PropTypes.string,
  testId: PropTypes.string,
};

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
      <Tooltip title={GROUP_TIP[group] ?? ""} describeChild>
        <span id={id} role="heading" aria-level={3}>
          {GROUP_TITLE[group]}
        </span>
      </Tooltip>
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

// The ⋯ button carries a hairline border, so it reads as a button. The
// theme sets the rest.
const OUTLINED_ICON = { border: "1px solid", borderColor: "divider" };

/**
 * The header's "⋯": "All changes (N)", once the last two weeks' changes are
 * read and there are some, which opens them in a popover (`onAllChanges`,
 * with the ⋯ button as its anchor), then "Explain a number" when
 * `onExplain` is given, which starts a new explanation, then "Mark a
 * change", as the design's menu has it. A Viewer can read explanations but
 * not start one, so for them that item is disabled and says why.
 */
function MoreMenu({ changes, onAllChanges, onExplain = null, onMark }) {
  const canRun = useCanStartRuns();
  const [menuAnchor, setMenuAnchor] = useState(null);
  const listed = Array.isArray(changes) && changes.length > 0;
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
        <Iconify icon="solar:menu-dots-bold" width={14} />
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
              // All changes opens from the ⋯ button, which outlives the
              // closed menu.
              onAllChanges(menuAnchor);
              setMenuAnchor(null);
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:history-linear" width={14} />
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
              <Iconify icon="solar:add-linear" width={14} />
            </ListItemIcon>
            <ListItemText
              primary="Explain a number"
              secondary={canRun ? null : VIEWER_CANT_RUN}
            />
          </MenuItem>
        )}
        <MenuItem
          data-testid="why-add-marker"
          onClick={() => {
            setMenuAnchor(null);
            onMark();
          }}
        >
          <ListItemIcon>
            <Iconify icon={LANE_ICON.agent} width={14} />
          </ListItemIcon>
          Mark a change
        </MenuItem>
      </Menu>
    </>
  );
}

MoreMenu.propTypes = {
  changes: PropTypes.array,
  /** Opens All changes on the given anchor. */
  onAllChanges: PropTypes.func.isRequired,
  onExplain: PropTypes.func,
  /** Opens the Mark a change drawer. */
  onMark: PropTypes.func.isRequired,
};

function NoChanges({ title = NO_CHANGES, description = null, action }) {
  return (
    <EmptyState
      icon="solar:chart-2-linear"
      title={title}
      description={description ?? undefined}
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

NoChanges.propTypes = {
  title: PropTypes.string,
  description: PropTypes.string,
  action: PropTypes.node,
};

// The server lists only the newest LIST_CAP, with no further pages, so a
// full list says older ones may be left out. One of those could name a change
// no card shows, so none is said to have moved nothing: `more` says where the
// line's other changes are.
function CapNote({ more }) {
  return (
    <Typography
      variant="s3"
      component="p"
      data-testid="why-list-cap"
      sx={{ m: 0, mb: 2, color: "text.tertiary" }}
    >
      Showing the newest {LIST_CAP}
      {more && ". The other changes are under All changes."}
    </Typography>
  );
}

CapNote.propTypes = { more: PropTypes.bool.isRequired };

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
  // All changes, open on `{ el, align }`: the count or the ⋯ button.
  const [allOpen, setAllOpen] = useState(null);
  // The hub page above holds the project it checked.
  const workspace = useOutletContext();
  const { currentWorkspaceId } = useWorkspace();
  const canCreate = useCanStartRuns();
  const fromTemplate = searchParams.get("new") === "1";
  // Previews and a flag that is off read nothing.
  const reading = flag.enabled && !preview;
  const query = useWhyExplanations(observeId, { enabled: reading });
  const recent = useRecentChanges(observeId, { enabled: reading });
  // The changes are seen once this page opens on them: the Reports
  // tab's "N new" then counts only the ones after now.
  useEffect(() => {
    if (reading && observeId) markChangesSeen(observeId);
  }, [reading, observeId]);
  const cached = Array.isArray(query.data);
  const status = query.isError ? errorStatus(query.error) : null;
  const refused = query.isError && isFinalError(status);
  const snapshots = useSnapshots(refused ? null : query.data, {
    enabled: reading && !refused,
  });

  if (!flag.ready) return <ContentSkeleton variant="page" label="Loading" />;
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;

  // The days alone until their changes are read; then the design's line, its
  // count opening those changes.
  let line = daysLine(recent.range);
  // One that moved in the days the line names is under Moved your numbers;
  // one that moved before them is saved history.
  const movedSince = recent.range.start;
  const projectName = workspace?.project?.name;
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
        projectName={typeof projectName === "string" ? projectName : undefined}
        voice={workspace?.project?.source === SIMULATOR_SOURCE}
      />
    );
  // The same days the count line names.
  const titleTip = [
    "Each card explains one number that moved and what led to it.",
    [projectName, windowText(allChangesWindow())].filter(Boolean).join(" · "),
  ]
    .filter(Boolean)
    .join(" ");
  const frame = (content, { action = null, withLine = true } = {}) => (
    <Frame
      observeId={observeId}
      line={withLine ? line : ""}
      action={action}
      titleTip={titleTip}
    >
      {content}
      {dialog}
      {drawer}
    </Frame>
  );
  const loading = (
    <ContentSkeleton variant="page" label="Loading change explanations" />
  );
  const retry = () => query.refetch();
  // In an empty state the empty block's button is the primary. With no
  // changes at all, it names the project and where changes come from.
  const emptyState = (title) => (
    <NoChanges
      title={title === NO_CHANGES ? noChangesTitle(projectName) : title}
      description={title === NO_CHANGES ? CHANGES_COME_FROM : null}
      action={<SaveButton onClick={open} label="Explain a number" />}
    />
  );

  if (preview === "loading") return frame(loading);
  if (preview === "error") {
    return frame(<ErrorState title={LOAD_FAILED} onRetry={retry} />, {
      withLine: false,
    });
  }
  if (preview === "empty") {
    // The line a project with no changes reads: the same fourteen days.
    const none = changesLine([], allChangesWindow(), 0);
    line = `${none.count}${none.tail}`;
    return frame(emptyState(NO_CHANGES));
  }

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
  // none is said to be named by no explanation. A run whose move another
  // run's card shows names no change as what moved the number.
  const roles = eventRoles(
    snapshots.list,
    hiddenRuns(query.data, movedSince, snapshots.byId),
  );
  const capped = cached && query.data.length >= LIST_CAP;
  // An older explanation missing from a capped or stale list could still
  // name one of these changes.
  const complete = snapshots.complete && !capped && !query.isError;
  // A change reads "No effect found" only where that group lists it.
  const rowOf = (event) => changeRow(event, roles, complete, movedSince);
  const changes = recent.events ? recent.events.map(rowOf) : null;
  // Every change counted that no card names, over the days the line counts
  // them in.
  const loose = recent.events
    ? looseChanges(recent.events, roles, movedSince)
    : [];
  // With no explanation at all, every change is one none explains: the page
  // lists them under the count line, as the design does, rather than only
  // saying nothing is saved. A run still working may yet name one, so then
  // none is listed.
  const nothingSaved = cached && query.data.length === 0;
  const untied =
    complete && (snapshots.list.length > 0 || nothingSaved)
      ? loose.map((event) => changeRow(event, roles, true))
      : [];
  // The changes the explanations checked and ruled out.
  const noEffect =
    complete && recent.events
      ? noEffectChanges(recent.events, roles, movedSince).map((event) =>
          changeRow(event, roles, true),
        )
      : [];
  // A change's explanation opens as its card does, named while it loads.
  const linkState = (explanationId) => {
    const id = String(explanationId);
    const row = (query.data ?? []).find((item) => String(item?.id) === id);
    const saved = snapshots.byId.get(id) ?? row;
    return saved ? weeklyState(saved) : WEEKLY_ORIGIN;
  };
  const groups = groupExplanations(query.data, movedSince, snapshots.byId);
  if (changes) {
    // How many of the changes moved a number, as the server's changes
    // summary counts them for the Reports badge and the pill. With none
    // named and a number that did move, its card says what is known of it:
    // the line says nothing.
    const named = movedCount(recent.events, roles, complete);
    const parts = changesLine(
      recent.events,
      recent.range,
      named === 0 && groups[GROUP.MOVED].length > 0 ? null : named,
    );
    line = (
      <>
        {changes.length > 0 ? (
          <Link
            component="button"
            type="button"
            variant="s1"
            aria-haspopup="dialog"
            data-testid="why-list-count-link"
            onClick={(event) =>
              setAllOpen({ el: event.currentTarget, align: "left" })
            }
            sx={{ verticalAlign: "baseline" }}
          >
            {parts.count}
          </Link>
        ) : (
          parts.count
        )}
        {parts.tail}
      </>
    );
  }
  const allChanges = changes && changes.length > 0 && (
    <AllChangesPopover
      changes={changes}
      range={recent.range}
      observeId={observeId}
      anchorEl={allOpen?.el ?? null}
      align={allOpen?.align ?? "right"}
      onClose={() => setAllOpen(null)}
      linkState={linkState}
    />
  );
  // The header's ⋯: All changes, then Explain a number unless the empty
  // state offers it, then Mark a change.
  const actions = ({ explain = true } = {}) => (
    <MoreMenu
      changes={changes}
      onAllChanges={(el) => setAllOpen({ el, align: "right" })}
      onExplain={explain ? open : null}
      onMark={() => setMarking(true)}
    />
  );

  const stale = (
    <>
      {query.isError ? <StaleNote onRetry={retry} /> : null}
      <PartialNote
        parts={recent.partial}
        data-testid="why-list-partial"
        sx={{ mb: 2 }}
      />
    </>
  );
  const sizeOf = (group) => {
    if (group === GROUP.UNEXPLAINED) return untied.length;
    if (group === GROUP.NO_EFFECT) return noEffect.length;
    return groups[group].length;
  };
  const shown = GROUP_ORDER.filter((group) => sizeOf(group) > 0);
  if (shown.length === 0) {
    // "No changes" only when the days' changes were all read and there were
    // none: not when a part of a lane was left unchecked.
    const quiet =
      recent.events !== null &&
      recent.partial.length === 0 &&
      loose.length === 0;
    return frame(
      <>
        {stale}
        {emptyState(quiet ? NO_CHANGES : NOTHING_SAVED)}
        {allChanges}
      </>,
      { action: actions({ explain: false }) },
    );
  }

  const listOf = (group) => {
    if (group === GROUP.UNEXPLAINED || group === GROUP.NO_EFFECT) {
      const ruledOut = group === GROUP.NO_EFFECT;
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
          {(ruledOut ? noEffect : untied).map((change) => (
            <UnexplainedCard
              key={change.id}
              change={change}
              {...(ruledOut && {
                note: NO_EFFECT_NOTE,
                testId: "why-no-effect-card",
              })}
            />
          ))}
        </Box>
      );
    }
    if (group === GROUP.UNFINISHED || group === GROUP.TOO_FEW) {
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
      {capped && (
        <CapNote more={(changes ?? []).some((change) => !change.lead)} />
      )}
      {shown.map((group) => (
        <Group key={group} group={group} count={sizeOf(group)}>
          {listOf(group)}
        </Group>
      ))}
      {allChanges}
    </>,
    { action: actions() },
  );
}
