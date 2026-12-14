import { paths } from "src/routes/paths";
import React, { useContext, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { QueryClientContext } from "@tanstack/react-query";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  ButtonBase,
  Chip,
  Drawer,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import MetricStrip from "src/components/metric-strip";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import TopicWhyButton from "../../why/TopicWhyButton";
import { useWhyInTopics } from "../../why/whyList";
import TopicsActionSlot from "../../TopicsActionSlot";
import { useTopicsConfig } from "../api/configApi";
import { useTopicDetail, fetchTopicUnits } from "../api/topicApi";
import { useTopicSessions, useTranscript } from "../api/topicSessionsApi";
import { PERIODS, liveTopicPath, reportWindow } from "../live/liveModel";
import { useLiveCohort } from "../live/liveCohort";
import { deltaText, metric, shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import { Choice, ScopeFilter } from "../TopicsScope";
import TopicTimeline from "../TopicTimeline";
import { DetailChart } from "../TopicDetailSummary";
import OutcomeBar from "../OutcomeBars";
import TopicFixPlan from "./TopicFixPlan";
import { CLOSE_LOOP_ID } from "./CloseLoop";

const row = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const section = { ...panel, p: 2 };
// A block inside a section: plain, as a panel never sits in a panel.
const inner = { minWidth: 0, fontVariantNumeric: "tabular-nums" };
const subtitle = { typography: "s1", color: "text.secondary" };
const DAY = 86400000;
const PAGE_SIZE = 6;

// What a change chip's tooltip compares against, when the server does not
// name its compare window.
const COMPARED = {
  prev7: "the previous 7 days",
  prev30: "the previous 30 days",
};

// One conversation's outcome: its label and badge colour. The server's
// outcome_labels rename them in the project's words.
const OUTCOMES = {
  resolved: ["Resolved", "success"],
  partial: ["Partly resolved", "warning"],
  escalated: ["Escalated", "warning"],
  unresolved: ["Unresolved", "error"],
  unclear: ["Unclear", "default"],
};
// The outcomes a conversation broke on: only these show the reply where it
// broke.
const BROKE = new Set(["unresolved", "escalated"]);

// The header says what kind of topic this is, never how it moved (the
// metric strip shows that). At most one of these shows, the first that
// applies. A topic still sorting also says where it came from; then
// whether an alert watches it.
const FLAGS = [
  [
    "silent_failure",
    "No errors",
    "These conversations end badly without an error, so only behaviour shows the problem",
  ],
  ["new", "New", null],
  [
    "no_tool",
    "No tool",
    "Users ask for it, but the agent has no tool that can do it",
  ],
];
const ORIGINS = {
  from_reports: "From Reports",
  from_review: "From review",
  from_ask: "From Ask",
};
const MAX_CHIPS = 2;

// The sections in the order that tells this topic's story first. The
// server names the story; anything else reads as the default. Concentrated
// and falls-short topics read as the design does (metrics, chart, Close the
// loop, then the breakdown); a silent failure leads with the breakdown,
// since only behaviour shows it.
const DEFAULT_ORDER = ["time", "loop", "cause", "bd", "subs"];
const STORY_ORDER = {
  silent: ["bd", "time", "loop", "cause", "subs"],
  concentrated: DEFAULT_ORDER,
  falls_short: DEFAULT_ORDER,
  default: DEFAULT_ORDER,
};

// The behaviour signals the server reads in every session, and how far
// over the project's rate counts as a lift (5 points, the server's rule).
const SIGNALS = {
  reasked: "Re-asked",
  corrected: "Corrected the agent",
  left_mid: "Left mid-conversation",
  asked_human: "Asked for a human",
};
const SIGNAL_LIFT = 0.05;

function headerChips(topic, alert) {
  const chips = topic?.chips ?? [];
  const has = (id) =>
    chips.includes(id) ||
    (id === "silent_failure" && topic?.silent_failure === true);
  const found = [];
  const flag = FLAGS.find(([id]) => has(id));
  if (flag) {
    const [id, label, tip] = flag;
    const since = Number.isFinite(Date.parse(topic.first_seen_at))
      ? `First seen ${shortDay(topic.first_seen_at)}`
      : null;
    found.push({ id, label, tip: id === "new" ? since : tip });
  }
  if (has("sorting") || topic?.sorting) {
    found.push({
      id: "sorting",
      label: "Sorting",
      tip: "Past sessions are still being sorted into this topic",
    });
    const origin = chips.find((id) => ORIGINS[id]);
    if (origin) found.push({ id: origin, label: ORIGINS[origin], tip: null });
  }
  if (alert)
    found.push({
      id: "alert",
      label: "Alert on",
      tip: "An alert watches this topic",
      color: "info",
    });
  return found.slice(0, MAX_CHIPS);
}

// What the changes are measured against, for a tooltip: the server's own
// name for its compare window ("same day last week" on a one-day range),
// else the chosen compare's.
function againstOf(compared, compare) {
  const label = compared?.mode !== "none" ? compared?.label : null;
  if (label) return label.charAt(0).toLowerCase() + label.slice(1);
  return COMPARED[compare] || "the previous period";
}

// A metric's change as a short chip, written as the topic lists write it
// (deltaText): points for a rate ("↓ 31 pp"), the amount itself for money,
// time and scores ("↑ $0.0070"), and the relative change for a count
// ("↑ 6%"), so every chip carries its unit. Colour only when the server
// calls the move significant; the colour says better or worse, not up or
// down.
function changeOf(cell, against) {
  if (!cell || !Number.isFinite(cell.delta)) return null;
  const points = (cell.delta_unit || cell.unit) === "pct";
  const size = Math.round(Math.abs(cell.delta) * 100);
  // The server sends a relative delta for anything but a rate; the lists
  // show the amount, read here from the two values.
  const amountMoved =
    !points &&
    cell.unit !== "count" &&
    Number.isFinite(cell.value) &&
    Number.isFinite(cell.previous)
      ? cell.value - cell.previous
      : null;
  const down = amountMoved != null ? amountMoved < 0 : cell.delta < 0;
  const worse = cell.higher_is_better ? down : !down;
  // A rate moved whenever it changed at all ("↑ <1 pp" under half a point,
  // as the lists write it); anything else from 1% of the value before.
  const moved = points ? Math.abs(cell.delta) >= 1e-8 : size > 0;
  const amount = points
    ? `${size || "under 1"} ${size > 1 ? "points" : "point"}`
    : `${size}%`;
  const share =
    points && cell.unit !== "pct" ? " as a share of this topic" : "";
  const before = Number.isFinite(cell.previous)
    ? ` (${metric(cell.previous, cell.unit)} before)`
    : "";
  const label = points
    ? deltaText(cell.delta, "pct")
    : amountMoved != null
      ? deltaText(amountMoved, cell.unit)
      : `${down ? "↓" : "↑"} ${size}%`;
  return {
    label: moved ? label : "–",
    color:
      moved && cell.significant ? (worse ? "error" : "success") : "default",
    moved,
    tip: `${moved ? `${down ? "Down" : "Up"} ${amount}${share}` : "No change"} vs ${against}${before}`,
  };
}

// The chart header's "92% → 61%": the same two figures as the metric strip
// (the compared period's rate, then this period's), not the chart's first
// and last days. The end value takes a colour only when the move is
// significant, as the strip's chip does.
function chartPeriod(cell, against) {
  if (!cell || cell.unit !== "pct") return undefined;
  if (!Number.isFinite(cell.previous) || !Number.isFinite(cell.value))
    return undefined;
  const down = cell.value < cell.previous;
  const moved = cell.value !== cell.previous && cell.significant;
  return {
    from: cell.previous,
    to: cell.value,
    worse: moved ? (cell.higher_is_better ? down : !down) : undefined,
    tip: `Over ${against}, then over this time range`,
  };
}

// The header's way into an explanation that already exists.
function whyLabel(lens, metrics) {
  const cell = (metrics ?? []).find(
    (m) => m.id === (lens === "short" ? "sessions" : "measure"),
  );
  if (!cell?.significant || !Number.isFinite(cell.delta) || !cell.delta)
    return "Why it changed";
  if (lens === "short") return cell.delta > 0 ? "Why it rose" : "Why it fell";
  return cell.delta < 0 ? "Why it dropped" : "Why it rose";
}

const dayKey = (value) => {
  const at = Date.parse(value);
  return Number.isFinite(at) ? new Date(at).toISOString().slice(0, 10) : null;
};

// The chart draws a dashed line for every group after the first. Only the
// releases this topic is clearly worse on are drawn, each on the day it
// shipped. The groups carry no counts, so the chart keeps its before and
// after reading instead of a per-version comparison.
function releaseMarker(markers, series) {
  if (!Array.isArray(markers) || series.length < 2) return null;
  const days = new Map(series.map((point) => [dayKey(point.day), point.day]));
  const seen = new Set();
  const releases = [];
  markers.forEach((item) => {
    if (!item?.attributed) return;
    const day = days.get(dayKey(item.at));
    if (!day || seen.has(day)) return;
    seen.add(day);
    releases.push({ date: day, label: item.name || "Release" });
  });
  if (!releases.length) return null;
  releases.sort((a, b) => Date.parse(a.date) - Date.parse(b.date));
  return { cohorts: [{ date: series[0].day, label: "Before" }, ...releases] };
}

// The topic as an earlier read of this project already knows it (the
// Topics list it was opened from, or this page in another window), so the
// page can name it while its own read loads.
function knownTopic(client, projectId, topicId) {
  if (!client || !projectId || !topicId) return null;
  const reads = client.getQueriesData({ queryKey: ["topics", projectId] });
  for (const [, data] of reads) {
    const found =
      data?.topic?.id === topicId
        ? data.topic
        : Array.isArray(data?.topics)
          ? data.topics.find((item) => item?.id === topicId)
          : null;
    if (found?.name) return found;
  }
  return null;
}

function Crumbs({ back, lensName, name }) {
  return (
    <Breadcrumbs
      aria-label="Breadcrumb"
      separator="/"
      sx={{
        typography: "s1",
        minWidth: 0,
        "& .MuiBreadcrumbs-separator": {
          mx: 0.75,
          color: "text.disabled",
        },
      }}
    >
      <Link
        component={RouterLink}
        to={back}
        color="text.secondary"
        underline="hover"
        variant="s1"
      >
        Topics
      </Link>
      <Link
        component={RouterLink}
        to={back}
        color="text.secondary"
        underline="hover"
        variant="s1"
      >
        {lensName}
      </Link>
      {name ? (
        <Typography
          component="span"
          variant="s1"
          color="text.primary"
          aria-current="page"
          sx={{ overflowWrap: "anywhere" }}
        >
          {name}
        </Typography>
      ) : (
        <Skeleton variant="text" width={120} />
      )}
    </Breadcrumbs>
  );
}
Crumbs.propTypes = {
  back: PropTypes.string.isRequired,
  lensName: PropTypes.string,
  name: PropTypes.string,
};

// A thin 0-100% bar for a share.
function ShareBar({ value, color = "primary.main" }) {
  return (
    <Box
      aria-hidden="true"
      sx={{
        flex: 1,
        minWidth: 40,
        height: 6,
        borderRadius: "3px",
        bgcolor: "action.hover",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          width: `${Math.max(0, Math.min(1, value || 0)) * 100}%`,
          height: "100%",
          bgcolor: color,
        }}
      />
    </Box>
  );
}
ShareBar.propTypes = { value: PropTypes.number, color: PropTypes.string };

// One "Which groups" card: an attribute's values, worst in red, with the
// server's one-line answer. An incidence card says what its share means.
function GroupCard({ group, unit, units, measureLabel }) {
  const incidence = group.kind === "incidence";
  return (
    <Stack sx={inner} gap={1}>
      <Stack {...row}>
        <Typography component="h4" sx={{ ...titleStyle, flex: 1 }}>
          {group.property.label}
        </Typography>
        <Box sx={subtitle}>{incidence ? "In this topic" : measureLabel}</Box>
      </Stack>
      {incidence && (
        <Box sx={subtitle}>
          Share of each value’s {units} that are in this topic
        </Box>
      )}
      {group.values.slice(0, 5).map((item, i) => (
        <Stack key={i} {...row}>
          <Typography variant="s1" noWrap title={item.label} sx={{ flex: 1 }}>
            {item.label}
          </Typography>
          <Box sx={subtitle}>{formatCount(item.sessions)}</Box>
          <Typography
            variant="s1"
            color={item.worse ? "error.main" : "text.primary"}
          >
            {metric(item.value, incidence ? "pct" : unit)}
          </Typography>
        </Stack>
      ))}
      {group.answer && group.answer !== "No values" && (
        <Typography
          variant="s1"
          color={group.worst ? "error.main" : "text.secondary"}
          data-testid="group-answer"
        >
          {group.answer}
        </Typography>
      )}
      {group.note && <Box sx={subtitle}>{group.note}</Box>}
    </Stack>
  );
}
GroupCard.propTypes = {
  group: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.string,
  measureLabel: PropTypes.string,
};

// "Re-asked 16%, 7 points above average": each behaviour signal in this
// topic against every session in scope.
function SignalsGrid({ signals, units }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,200px),1fr))",
        gap: 1.5,
      }}
    >
      {Object.entries(SIGNALS)
        .filter(([key]) => Number.isFinite(signals[key]?.rate))
        .map(([key, label]) => {
          const { rate, project_rate: usual } = signals[key];
          const gap = Number.isFinite(usual) ? rate - usual : null;
          const points = gap == null ? null : Math.round(Math.abs(gap) * 100);
          const lifted = gap != null && gap >= SIGNAL_LIFT - 1e-9;
          return (
            <Stack key={key} sx={inner} gap={0.75}>
              <Box sx={subtitle}>{label}</Box>
              <Stack direction="row" alignItems="baseline" gap={0.75}>
                <Typography
                  sx={{
                    fontSize: 20,
                    lineHeight: "28px",
                    fontWeight: 600,
                    color: lifted ? "error.main" : "text.primary",
                  }}
                >
                  {metric(rate, "pct")}
                </Typography>
                {points != null && (
                  <Box sx={subtitle}>
                    {points === 0
                      ? "Same as average"
                      : `${points} ${points === 1 ? "point" : "points"} ${gap > 0 ? "above" : "below"} average`}
                  </Box>
                )}
              </Stack>
              <Stack {...row} flexWrap="nowrap">
                <Box sx={{ ...subtitle, width: 76 }}>This topic</Box>
                <ShareBar
                  value={rate}
                  color={lifted ? "error.main" : "primary.main"}
                />
                <Box sx={subtitle}>{metric(rate, "pct")}</Box>
              </Stack>
              {Number.isFinite(usual) && (
                <Stack {...row} flexWrap="nowrap">
                  <Box sx={{ ...subtitle, width: 76 }}>All {units}</Box>
                  <ShareBar value={usual} color="text.disabled" />
                  <Box sx={subtitle}>{metric(usual, "pct")}</Box>
                </Stack>
              )}
            </Stack>
          );
        })}
    </Box>
  );
}
SignalsGrid.propTypes = {
  signals: PropTypes.object.isRequired,
  units: PropTypes.string,
};

// The other lens inside this topic: the share of its sessions in each,
// red where it is far over that topic's usual share.
function CrossLens({ items }) {
  return (
    <Stack gap={0.75} sx={inner}>
      {items.map((item) => (
        <Stack key={item.topic_id} {...row} flexWrap="nowrap">
          <Typography
            variant="s1"
            noWrap
            title={item.name}
            sx={{ flex: "0 1 40%", minWidth: 0 }}
          >
            {item.name}
          </Typography>
          <ShareBar
            value={item.share}
            color={item.high ? "error.main" : "primary.main"}
          />
          <Typography
            variant="s1"
            color={item.high ? "error.main" : "text.primary"}
            title={
              Number.isFinite(item.usual_share)
                ? `${metric(item.usual_share, "pct")} across the project`
                : undefined
            }
          >
            {metric(item.share, "pct")}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}
CrossLens.propTypes = { items: PropTypes.array.isRequired };

// One Breakdown card with a tab for each way the server breaks the topic
// down: Which groups, What users did, and the other lens (Falls short on a
// request topic, Requests on a falls-short one). A silent failure opens on
// what users did.
function Breakdown({ data, lens, unit, measureLabel, silent }) {
  const units = data.unit_label?.many || "sessions";
  const groups = Array.isArray(data.concentration) ? data.concentration : [];
  const signals =
    data.signals && typeof data.signals === "object" ? data.signals : {};
  const cross = Array.isArray(data.cross_lens) ? data.cross_lens : [];
  const hasSignals = Object.keys(SIGNALS).some((key) =>
    Number.isFinite(signals[key]?.rate),
  );
  const tabs = [
    groups.length > 0 && { id: "groups", label: "Which groups" },
    hasSignals && { id: "did", label: "What users did" },
    cross.length > 0 && {
      id: "cross",
      label: lens === "want" ? "Falls short" : "Requests",
    },
  ].filter(Boolean);
  const [picked, setPicked] = useState(null);
  if (!tabs.length) return null;
  const first =
    silent && tabs.some((tab) => tab.id === "did") ? "did" : tabs[0].id;
  const current = tabs.some((tab) => tab.id === picked) ? picked : first;
  return (
    <Stack gap={1.5} sx={section} component="section" aria-label="Breakdown">
      <Stack {...row}>
        <Typography component="h3" sx={titleStyle}>
          Breakdown
        </Typography>
        {tabs.length > 1 && (
          <ToggleButtonGroup
            exclusive
            size="small"
            value={current}
            aria-label="Break the topic down by"
            onChange={(_, next) => next && setPicked(next)}
          >
            {tabs.map((tab) => (
              <ToggleButton key={tab.id} value={tab.id}>
                {tab.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        )}
      </Stack>
      {current === "groups" && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns:
              "repeat(auto-fit,minmax(min(100%,260px),1fr))",
            gap: 1.5,
          }}
        >
          {groups.map((group) => (
            <GroupCard
              key={group.property.key}
              group={group}
              unit={unit}
              units={units}
              measureLabel={measureLabel}
            />
          ))}
        </Box>
      )}
      {current === "did" && <SignalsGrid signals={signals} units={units} />}
      {current === "cross" && <CrossLens items={cross} />}
    </Stack>
  );
}
Breakdown.propTypes = {
  data: PropTypes.object.isRequired,
  lens: PropTypes.string,
  unit: PropTypes.string,
  measureLabel: PropTypes.string,
  silent: PropTypes.bool,
};

function Transcript({ projectId, lens, id, close }) {
  const query = useTranscript(projectId, id, lens);
  // A conversation with no stored transcript is a 404: there is nothing to
  // retry, so it reads as the empty state, with the server's message.
  const gone =
    query.isError &&
    Number(query.error?.statusCode ?? query.error?.response?.status) === 404;
  return (
    <Drawer
      anchor="right"
      open
      onClose={close}
      PaperProps={{
        role: "dialog",
        "aria-label": "Conversation",
        sx: { width: "min(100vw,460px)", p: 2.5 },
      }}
    >
      <Stack {...row} justifyContent="space-between" sx={{ mb: 2 }}>
        <Typography component="h2" variant="m2">
          Conversation
        </Typography>
        <Button color="inherit" size="small" onClick={close}>
          Close
        </Button>
      </Stack>
      {gone ? (
        <Stack gap={0.5}>
          <Typography variant="s1" fontWeight={600}>
            No retained transcript
          </Typography>
          {query.error?.message && (
            <Typography variant="s1" color="text.secondary">
              {query.error.message}
            </Typography>
          )}
        </Stack>
      ) : query.isError ? (
        <ErrorState title="Conversation unavailable" onRetry={query.refetch} />
      ) : query.isLoading ? (
        <Skeleton height={160} />
      ) : (
        <Stack gap={1.5}>
          {query.data?.turns?.length ? (
            query.data.turns.map((turn) => (
              <Box
                key={turn.index}
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  bgcolor: turn.broke ? "status.warning.bg" : "action.hover",
                }}
              >
                <Typography variant="s1" fontWeight={600}>
                  {turn.tool?.name || turn.role}
                  {turn.broke && " · First issue"}
                </Typography>
                <Typography
                  component="div"
                  variant="m3"
                  sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
                >
                  {turn.text}
                </Typography>
              </Box>
            ))
          ) : (
            <Typography variant="s1">
              {query.data?.summary || "No retained transcript"}
            </Typography>
          )}
        </Stack>
      )}
    </Drawer>
  );
}
Transcript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  close: PropTypes.func.isRequired,
};

// One line of a conversation row: what the user asked, or the agent reply
// where the conversation broke (tinted).
function Turn({ who, text, broke = false }) {
  return (
    <Box
      component="span"
      title={broke ? "Broke here" : undefined}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 0.75,
        minWidth: 0,
        px: 0.75,
        py: 0.25,
        borderRadius: "4px",
        ...(broke && { bgcolor: "status.danger.bg" }),
      }}
    >
      <Iconify
        icon={who === "user" ? "solar:user-linear" : "solar:cpu-bolt-linear"}
        width={14}
        aria-hidden="true"
        sx={{ mt: 0.25, flexShrink: 0, color: "text.secondary" }}
      />
      <Typography
        component="span"
        variant="s1"
        title={text}
        sx={{
          minWidth: 0,
          overflow: "hidden",
          overflowWrap: "anywhere",
          display: "-webkit-box",
          WebkitLineClamp: 2,
          WebkitBoxOrient: "vertical",
        }}
      >
        <Box component="span" sx={visuallyHidden}>
          {who === "user" ? "Asked: " : "Reply where it broke: "}
        </Box>
        {text}
      </Typography>
    </Box>
  );
}
Turn.propTypes = {
  who: PropTypes.oneOf(["user", "agent"]).isRequired,
  text: PropTypes.string.isRequired,
  broke: PropTypes.bool,
};

function Evidence({ projectId, topicId, range, open, unit, labels }) {
  const [cursors, setCursors] = useState([]);
  const [failed, setFailed] = useState(false);
  const query = useTopicSessions(projectId, topicId, {
    ...range,
    kind: failed ? "ended_badly" : "all",
    cursor: cursors.at(-1),
    page_size: PAGE_SIZE,
  });
  const result = query.data;
  return (
    <Stack spacing={1} sx={section}>
      <Stack {...row}>
        <Typography component="h3" sx={{ ...titleStyle, flex: 1 }}>
          Conversations
        </Typography>
        {/* A filter, so both choices show and the selected one reads as on. */}
        <ToggleButtonGroup
          exclusive
          size="small"
          value={failed ? "ended_badly" : "all"}
          aria-label="Which conversations"
          onChange={(_, next) => {
            if (!next) return;
            setFailed(next === "ended_badly");
            setCursors([]);
          }}
        >
          <ToggleButton value="all">All</ToggleButton>
          <ToggleButton value="ended_badly">Ended badly</ToggleButton>
        </ToggleButtonGroup>
      </Stack>
      {query.isError ? (
        <ErrorState
          title="Could not load conversations"
          onRetry={query.refetch}
        />
      ) : query.isLoading ? (
        <Skeleton height={120} />
      ) : (
        <>
          {result?.rows?.map((item) => {
            const outcome = OUTCOMES[item.outcome];
            const attribute = (item.chips ?? []).find((chip) => chip?.value);
            return (
              <ButtonBase
                key={item.unit_id}
                onClick={() => open(item.unit_id)}
                sx={{
                  py: 1,
                  gap: 0.5,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "stretch",
                  textAlign: "left",
                  borderTop: "1px solid",
                  borderColor: "divider",
                  "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
                }}
              >
                <Box
                  component="span"
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    gap: 0.75,
                    minWidth: 0,
                    px: 0.75,
                  }}
                >
                  {outcome && (
                    <Chip
                      component="span"
                      size="small"
                      label={labels?.[item.outcome] || outcome[0]}
                      color={outcome[1]}
                    />
                  )}
                  {attribute && (
                    <Chip
                      component="span"
                      size="small"
                      variant="outlined"
                      label={attribute.value}
                      title={`${attribute.label || attribute.key}: ${attribute.value}`}
                      sx={{ maxWidth: 180 }}
                    />
                  )}
                  <Box
                    component="span"
                    sx={{ ...subtitle, ml: "auto", whiteSpace: "nowrap" }}
                  >
                    {shortDay(item.started_at)}
                  </Box>
                </Box>
                <Turn
                  who="user"
                  text={item.ask || item.summary || item.unit_id}
                />
                {item.broke_reply && BROKE.has(item.outcome) && (
                  <Turn who="agent" text={item.broke_reply} broke />
                )}
              </ButtonBase>
            );
          })}
          {!result?.rows?.length && (
            <Typography variant="s1" color="text.secondary">
              No matching conversations
            </Typography>
          )}
          <Stack {...row} justifyContent="flex-end">
            <Box sx={{ ...subtitle, mr: "auto" }}>
              {formatCount(result?.total)} {unit}
            </Box>
            <Button
              size="small"
              disabled={!cursors.length}
              onClick={() => setCursors(cursors.slice(0, -1))}
            >
              Previous
            </Button>
            <Button
              size="small"
              disabled={!result?.next_cursor}
              onClick={() => setCursors([...cursors, result.next_cursor])}
            >
              Next
            </Button>
          </Stack>
        </>
      )}
    </Stack>
  );
}
Evidence.propTypes = {
  projectId: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  range: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  unit: PropTypes.string,
  // The outcomes in the project's words, by bucket.
  labels: PropTypes.object,
};

function ChangeChip({ change, to }) {
  const link = to
    ? { component: RouterLink, to, clickable: true }
    : { component: "span" };
  return (
    <Tooltip
      arrow
      title={to ? `${change.tip}. Open the explanation.` : change.tip}
    >
      <Chip
        size="small"
        label={change.label}
        color={change.color}
        {...link}
        sx={{ mt: 0.5, fontVariantNumeric: "tabular-nums" }}
      />
    </Tooltip>
  );
}
ChangeChip.propTypes = {
  change: PropTypes.object.isRequired,
  to: PropTypes.string,
};

// The topic's other actions. Ask and New report hand the topic's sessions
// over; the header keeps one secondary action and the plan.
function TopicMenu({ busy, askDenied, onAsk, onReport }) {
  const [anchor, setAnchor] = useState(null);
  const choose = (action) => () => {
    setAnchor(null);
    action();
  };
  return (
    <>
      <Tooltip title="More topic actions" arrow>
        <IconButton
          size="small"
          aria-label="More topic actions"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ border: "1px solid", borderColor: "divider" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem disabled={busy} onClick={choose(onAsk)}>
          <ListItemIcon>
            <Iconify icon="solar:chat-round-line-linear" width={16} />
          </ListItemIcon>
          <ListItemText>Ask about it</ListItemText>
          {askDenied && <EnterpriseMark compact />}
        </MenuItem>
        <MenuItem disabled={busy} onClick={choose(onReport)}>
          <ListItemIcon>
            <Iconify icon="solar:document-text-linear" width={16} />
          </ListItemIcon>
          <ListItemText>New report</ListItemText>
        </MenuItem>
      </Menu>
    </>
  );
}
TopicMenu.propTypes = {
  busy: PropTypes.bool,
  askDenied: PropTypes.bool,
  onAsk: PropTypes.func.isRequired,
  onReport: PropTypes.func.isRequired,
};

// The time range and filters live here, outside the part keyed on the
// selection, so they stay put while the topic reads again and a filter
// panel stays open across an apply.
export default function LiveTopicDetail() {
  const { observeId: projectId, lens } = useParams();
  const [params, setParams] = useSearchParams();
  const cohort = params.get("cohort");
  const { missing, filters, rows, save } = useLiveCohort(projectId, cohort);
  const config = useTopicsConfig(projectId);
  const [initial] = useState(() => reportWindow("14", Date.now()));
  const start = params.get("start") || initial.start;
  const end = params.get("end") || initial.end;
  const days = (Date.parse(end) - Date.parse(start)) / DAY;
  const current = PERIODS.find((period) => Number(period.id) === days);
  const periods = current
    ? PERIODS
    : [
        {
          id: "custom",
          label: `${shortDay(start)} – ${shortDay(end)}`,
          disabled: true,
        },
        ...PERIODS,
      ];
  // A new window or a new set of filters is a new address, so the topic
  // reads again. The goal the Topics list suggested was set for its own
  // window and filters, so it does not carry over to new ones.
  const choosePeriod = (id) => {
    if (!PERIODS.some((period) => period.id === id)) return;
    const span = reportWindow(id, Math.floor(Date.now() / 30000) * 30000);
    const next = new URLSearchParams(params);
    next.set("start", span.start);
    next.set("end", span.end);
    next.delete("example");
    next.delete("goal");
    setParams(next);
  };
  const applyRows = (nextRows) => {
    try {
      if (nextRows.length && !save) throw new Error("Missing project scope");
      const key = nextRows.length ? save(nextRows) : null;
      const next = new URLSearchParams(params);
      if (key) next.set("cohort", key);
      else next.delete("cohort");
      next.delete("example");
      next.delete("goal");
      setParams(next);
    } catch {
      enqueueSnackbar(
        "Could not apply these filters. Your selection is unchanged.",
        { variant: "error" },
      );
    }
  };
  if (missing)
    return (
      <Alert severity="warning" sx={{ m: 3 }}>
        This selection is unavailable.{" "}
        <Link
          component={RouterLink}
          to={
            paths.dashboard.insightsHub.overview(projectId) +
            "?" +
            new URLSearchParams({ lens })
          }
        >
          Reapply filters in Topics
        </Link>
      </Alert>
    );
  return (
    <>
      {/* In the hub these sit in the page header, beside the project; on a
          narrow screen they stay here, above the topic. */}
      <Box
        sx={{
          px: { xs: 1.5, sm: 3 },
          pt: 2,
          display: "flex",
          justifyContent: "flex-end",
          flexWrap: "wrap",
          gap: 1,
          "&:empty": { display: "none" },
        }}
      >
        <TopicsActionSlot name="scopeActions">
          <Choice
            label="Time range"
            icon="solar:calendar-linear"
            options={periods}
            value={current?.id ?? "custom"}
            onSelect={choosePeriod}
          />
          <ScopeFilter
            projectId={projectId}
            rows={rows}
            onApply={applyRows}
            unit={config.data?.unit}
          />
        </TopicsActionSlot>
      </Box>
      <ScopedTopic
        key={cohort ?? "all"}
        cohort={cohort}
        filters={filters}
        start={start}
        end={end}
      />
    </>
  );
}

function ScopedTopic({ cohort, filters, start, end }) {
  const { observeId: projectId, topicId, lens } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const range = { start, end, ...(cohort ? { cohort, filters } : {}) };
  const why = useWhyInTopics();
  const config = useTopicsConfig(projectId);
  const basic =
    config.data?.reading_mode === "basic" ||
    (!config.data && params.get("basic") === "1");
  const measure =
    params.get("measure") ||
    (basic
      ? "error_share"
      : lens === "short"
        ? "ended_badly"
        : "resolution_rate");
  const compare = params.get("compare") || "prev7";
  const query = useTopicDetail(projectId, topicId, {
    ...range,
    measure,
    compare,
  });
  const data = query.data;
  const topic = data?.topic;
  // No provider in some embeds; then the page simply has no earlier read.
  const client = useContext(QueryClientContext);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const canRun = useCanStartRuns();
  const denied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const active = useRef(null);
  useEffect(() => () => active.current?.abort(), []);
  const backParams = new URLSearchParams({ lens, measure, compare });
  if (cohort) backParams.set("cohort", cohort);
  const days = (Date.parse(range.end) - Date.parse(range.start)) / DAY;
  if ([1, 7, 14, 30].includes(days)) backParams.set("days", String(days));
  const back =
    paths.dashboard.insightsHub.overview(projectId) + "?" + backParams;
  const lensName =
    (config.data?.lenses ?? []).find((item) => item?.id === lens)?.name ||
    lens;
  // While the topic reads, the way back and its name (when an earlier read
  // knows it) show at once; only the numbers and sections wait.
  if (query.isLoading) {
    const known = knownTopic(client, projectId, topicId);
    return (
      <Stack
        spacing={2}
        aria-busy="true"
        sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}
      >
        <Crumbs back={back} lensName={lensName} name={known?.name} />
        {known?.name ? (
          <Typography
            component="h2"
            variant="m1"
            sx={{ fontWeight: 600, minWidth: 0, overflowWrap: "anywhere" }}
          >
            {known.name}
          </Typography>
        ) : (
          <Skeleton variant="text" width={240} height={24} />
        )}
        <Skeleton
          variant="rounded"
          height={96}
          aria-label="Loading topic metrics"
        />
        <Skeleton variant="rounded" height={240} />
      </Stack>
    );
  }
  if (query.isError || !topic || topic.id !== topicId || topic.lens !== lens)
    return (
      <Stack sx={{ m: 3 }} gap={2}>
        <Link component={RouterLink} to={back}>
          Back to Topics
        </Link>
        <ErrorState title="This topic is unavailable" onRetry={query.refetch} />
      </Stack>
    );
  const scope = {
    project_id: projectId,
    lens,
    measure,
    compare,
    basic,
    ...range,
  };
  const path = (id) => liveTopicPath(scope, { id, lens });
  if (topic.merged_into)
    return (
      <Alert severity="info" sx={{ m: 3 }}>
        This topic moved to{" "}
        <Link component={RouterLink} to={path(topic.merged_into.id)}>
          {topic.merged_into.name}
        </Link>
      </Alert>
    );
  // The server's goal for this window and these filters; else the one the
  // Topics list suggested, which the address keeps only while the window
  // and filters it was set for stay.
  const listGoal = params.has("goal") ? Number(params.get("goal")) : null;
  const goal = Number.isFinite(data.goal) ? data.goal : listGoal;
  // The window the changes are measured against, as the server names it
  // ("Previous 7 days", "Same day last week").
  const comparedWith =
    data.compare?.mode !== "none" && data.compare?.label
      ? data.compare.label
      : null;
  const against = againstOf(data.compare, compare);
  // The series always spans the server's 14 days, whatever the time range.
  const seriesDays = Number.isFinite(data.series_days) ? data.series_days : 14;
  const value =
    data.metrics?.find((m) => m.id === "measure") ??
    data.metrics?.find((m) => m.id === measure);
  const unit = value?.unit ?? "pct";
  const example = params.get("example");
  const open = (id) => {
    const next = new URLSearchParams(params);
    if (id) next.set("example", id);
    else next.delete("example");
    setParams(next, { replace: true });
  };
  const handoff = async (ask) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    const controller = new AbortController();
    active.current = controller;
    try {
      const selected = await fetchTopicUnits(
        projectId,
        topicId,
        { ...range, limit: 1000 },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (!selected.unit_ids?.length) {
        setError("No retained sessions to open.");
        return;
      }
      const population = selected.unit_ids.map((id) => ({
        id,
        time: "",
        user_id: "",
      }));
      // Ask and Reports already lead with the count handed over, so the
      // label names the topic, and how many it has when only the newest go.
      const of =
        selected.truncated && topic.sessions > population.length
          ? ` · newest of ${formatCount(topic.sessions)}`
          : "";
      const base = {
        unit: data.unit,
        population,
        label: `${topic.name}${of}`,
        source: "Topics",
        back: {
          label: "Back to topic",
          href: path(topic.id),
          from: `From topic: ${topic.name}`,
        },
      };
      navigate(
        ask
          ? askLink(
              projectId,
              {
                ...base,
                questions: [
                  {
                    answerType: "yes_no",
                    question: `Was the request for “${topic.name}” resolved?`,
                  },
                ],
              },
              { target: "hub" },
            )
          : insightsReportLink(
              projectId,
              {
                ...base,
                question: `What prevents resolution for “${topic.name}”?`,
              },
              { target: "hub" },
            ),
      );
    } catch {
      if (!controller.signal.aborted)
        setError("Could not load the selected sessions.");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  };
  // A saved explanation opens directly; with filters on, the header offers a
  // new one for the filtered sessions instead. Both need explanations on.
  const explains = why.on && !cohort;
  const whyHref =
    explains && topic.why?.explanation_id && topic.why.clickable !== false
      ? paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id)
      : null;
  const chips = headerChips(topic, data.alert);
  const strip = (data.metrics ?? []).map((cell) => {
    const change = changeOf(cell, against);
    const explained =
      explains && change?.moved && cell.why?.explanation_id
        ? paths.dashboard.insightsHub.why(projectId, cell.why.explanation_id)
        : undefined;
    return {
      key: cell.id,
      label: cell.label,
      value: metric(cell.value, cell.unit),
      tooltip: cell.hint || undefined,
      hint: change ? <ChangeChip change={change} to={explained} /> : undefined,
    };
  });
  const entries = (data.series ?? []).map((d) => ({
    date: d.date,
    value: d.measure,
    sessions: d.sessions,
  }));
  const dailyResolution =
    !basic && measure === "resolution_rate" && unit === "pct"
      ? entries
          .filter((entry) => Number.isFinite(Date.parse(entry.date)))
          .map((entry) => ({
            day: entry.date,
            sessions: entry.sessions,
            resolution:
              entry.sessions > 0 &&
              Number.isFinite(entry.value) &&
              entry.value >= 0 &&
              entry.value <= 1
                ? entry.value
                : null,
          }))
      : [];
  const series = [
    {
      ...topic,
      daily: entries,
      sparkline: entries.map((d) => ({ date: d.date, value: d.sessions })),
    },
  ];
  const parts = {
    time:
      dailyResolution.length > 1 ? (
        <Box>
          <DetailChart
            series={dailyResolution}
            marker={releaseMarker(data.markers, dailyResolution)}
            period={chartPeriod(value, against)}
            fit
            smooth
          />
          <Box sx={{ ...subtitle, mt: 0.75 }} data-testid="topic-chart-span">
            Daily · last {seriesDays} days
          </Box>
        </Box>
      ) : (
        entries.length > 1 && (
          <Box sx={panel}>
            <Typography component="h3" sx={{ ...titleStyle, px: 2, pt: 2 }}>
              {value?.label || measure.replaceAll("_", " ")} · last{" "}
              {seriesDays} days
            </Typography>
            <TopicTimeline
              topics={series}
              measure={{ label: value?.label || measure, unit }}
            />
          </Box>
        )
      ),
    loop: (
      <TopicFixPlan
        projectId={projectId}
        topic={topic}
        lens={lens}
        unit={data.unit}
        window={range}
        basic={basic}
        key={basic ? "errors" : "resolution"}
        goal={
          measure === "resolution_rate" && goal > 0 && goal <= 1 ? goal : null
        }
        alert={data.alert}
        askDenied={denied}
        onEval={() => handoff(true)}
      />
    ),
    cause: !cohort && topic.root_cause?.text && (
      <Box sx={section}>
        <Typography component="h3" sx={titleStyle}>
          Reported cause
        </Typography>
        <Typography variant="s1">{topic.root_cause.text}</Typography>
      </Box>
    ),
    subs: data.subtopics?.length > 0 && (
      <Stack gap={1} sx={section}>
        <Typography component="h3" sx={titleStyle}>
          Subtopics
        </Typography>
        {data.subtopics.map((sub) => (
          <Box
            key={sub.id}
            component={RouterLink}
            to={path(sub.id)}
            sx={{
              display: "grid",
              alignItems: "center",
              gridTemplateColumns: "minmax(0,1fr) auto minmax(55px,1fr) auto",
              gap: 1,
              textDecoration: "none",
              color: "text.primary",
              py: 0.5,
              "&:hover": { bgcolor: "action.hover" },
            }}
          >
            <Typography variant="s1" title={sub.name} noWrap>
              {sub.name}
            </Typography>
            <Box sx={subtitle}>{formatCount(sub.sessions)}</Box>
            <OutcomeBar
              topic={sub}
              max={topic.sessions}
              labels={data.outcome_labels}
              units={data.unit_label}
            />
            <Box sx={subtitle}>{metric(sub.measure?.value, unit)}</Box>
          </Box>
        ))}
      </Stack>
    ),
    bd: (
      <Breakdown
        data={data}
        lens={lens}
        unit={unit}
        measureLabel={value?.label}
        silent={data.story === "silent"}
      />
    ),
  };
  const order = STORY_ORDER[data.story] ?? STORY_ORDER.default;
  const changed = strip.some((item) => item.hint);
  return (
    <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
      <Stack {...row}>
        <Crumbs
          back={back}
          lensName={data.lens?.name || lens}
          name={topic.name}
        />
        {cohort && (
          <Box sx={{ ...subtitle, ml: "auto" }}>
            {filters.length} active filter{filters.length === 1 ? "" : "s"}
          </Box>
        )}
      </Stack>
      <Stack {...row}>
        <Typography
          component="h2"
          variant="m1"
          sx={{ fontWeight: 600, minWidth: 0, overflowWrap: "anywhere" }}
        >
          {topic.name}
        </Typography>
        {chips.map((chip) => (
          <Tooltip key={chip.id} title={chip.tip ?? ""} arrow>
            <Chip size="small" label={chip.label} color={chip.color} />
          </Tooltip>
        ))}
        <Box sx={{ flex: "1 1 auto" }} />
        {topic.sessions > 0 && (
          <Stack direction="row" alignItems="center" gap={1}>
            {whyHref ? (
              <Button
                component={RouterLink}
                to={whyHref}
                state={{ from: "topics" }}
                size="small"
                color="inherit"
                variant="outlined"
                startIcon={<Iconify icon="solar:stars-minimalistic-linear" />}
              >
                {whyLabel(lens, data.metrics)}
              </Button>
            ) : (
              <TopicWhyButton
                projectId={projectId}
                topicId={topicId}
                lens={lens}
                measure={measure}
                name={topic.name}
                {...range}
              />
            )}
            {canRun && (
              <>
                <Button
                  size="small"
                  variant="contained"
                  startIcon={<Iconify icon="solar:routing-2-linear" />}
                  onClick={() =>
                    document
                      .getElementById(CLOSE_LOOP_ID)
                      ?.scrollIntoView({ behavior: "smooth" })
                  }
                >
                  Fix plan
                </Button>
                <TopicMenu
                  busy={busy}
                  askDenied={denied}
                  onAsk={() => handoff(true)}
                  onReport={() => handoff(false)}
                />
              </>
            )}
          </Stack>
        )}
      </Stack>
      {topic.description && (
        <Typography
          variant="s1"
          color="text.secondary"
          data-testid="topic-description"
          sx={{ overflowWrap: "anywhere" }}
        >
          {topic.description}
        </Typography>
      )}
      {error && (
        <Alert severity="error" onClose={() => setError(null)}>
          {error}
        </Alert>
      )}
      {!topic.sessions ? (
        <Alert severity="info">No sorted sessions in this time range.</Alert>
      ) : (
        <>
          {strip.length > 0 && (
            <Box component="section" aria-label="Topic metrics">
              <MetricStrip items={strip} />
              {changed && (
                <Box sx={{ ...subtitle, mt: 0.75 }}>
                  {comparedWith
                    ? `vs ${comparedWith}`
                    : `Changes are against ${against}.`}
                </Box>
              )}
            </Box>
          )}
          {order.map((id) => (
            <React.Fragment key={id}>{parts[id] || null}</React.Fragment>
          ))}
          <Evidence
            projectId={projectId}
            topicId={topicId}
            range={range}
            open={open}
            unit={data.unit_label.many}
            labels={data.outcome_labels}
          />
        </>
      )}
      {example && (
        <Transcript
          projectId={projectId}
          lens={lens}
          id={example}
          close={() => open(null)}
        />
      )}
    </Stack>
  );
}

ScopedTopic.propTypes = {
  cohort: PropTypes.string,
  filters: PropTypes.array.isRequired,
  start: PropTypes.string.isRequired,
  end: PropTypes.string.isRequired,
};
