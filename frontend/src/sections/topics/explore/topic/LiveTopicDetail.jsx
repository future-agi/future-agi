import { paths } from "src/routes/paths";
import React, { useContext, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { QueryClientContext } from "@tanstack/react-query";
import {
  Link as RouterLink,
  useNavigate,
  useOutletContext,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { SIMULATOR_SOURCE } from "src/sections/insights-hub/insightsHubLinks";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Chip,
  Link,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import MetricStrip from "src/components/metric-strip";
import SideDrawer from "src/components/side-drawer";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { MAX_HANDOVER } from "src/sections/projects/LLMTracing/InstantEval/page/askPopulation";
import {
  askLink,
  insightsReportLink,
} from "src/sections/projects/observeHandoff";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import TopicWhyButton from "../../why/TopicWhyButton";
import { startExplanation } from "../../why/whyApi";
import { causeTip, releaseCompareRequest, seeWhyTip } from "../../why/whyEntry";
import { useWhyInTopics } from "../../why/whyList";
import TopicsActionSlot from "../../TopicsActionSlot";
import { useTopicsConfig } from "../api/configApi";
import { useTopicDetail, fetchTopicUnits } from "../api/topicApi";
import { useTranscript } from "../api/topicSessionsApi";
import {
  PERIODS,
  liveTopicPath,
  periodOfWindow,
  reportWindow,
} from "../live/liveModel";
import { useLiveCohort } from "../live/liveCohort";
import { deltaText, metric, shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import { Choice, NoMatches, ScopeChips, ScopeFilter } from "../TopicsScope";
import TopicTimeline from "../TopicTimeline";
import { DetailChart } from "../TopicDetailSummary";
import OutcomeBar from "../OutcomeBars";
import TopicFixPlan from "./TopicFixPlan";
import { CLOSE_LOOP_ID } from "./CloseLoop";
import TopicConversations from "./TopicConversations";
import TopicFacts, { headerChips } from "./TopicFacts";
import TopicMenu from "./TopicMenu";
import TopicMap from "./TopicMap";
import { runTopicEdit, undoTopicChange } from "./topicEdits";
import { checkQuestion, explainQuestion } from "../topicHandoffs";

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
const HOUR = 3600000;
// The most sessions a report reads, so the most a topic hands it.
const REPORT_HANDOVER = 1000;

// What a change chip's tooltip compares against, when the server does not
// name its compare window.
const COMPARED = {
  prev7: "the previous 7 days",
  prev30: "the previous 30 days",
};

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

// The header's way into an explanation that already exists. A move for the
// better reads "Why it improved", as on the landing; a move for the worse
// keeps its literal words. With no direction known, the move is named as it
// went. On the short lens fewer sessions falling short is the better way.
function whyLabel(lens, metrics) {
  const cell = (metrics ?? []).find(
    (m) => m.id === (lens === "short" ? "sessions" : "measure"),
  );
  if (!cell?.significant || !Number.isFinite(cell.delta) || !cell.delta)
    return "Why it changed";
  const fell = cell.delta < 0;
  const higherIsBetter =
    lens === "short"
      ? false
      : typeof cell.higher_is_better === "boolean"
        ? cell.higher_is_better
        : null;
  if (higherIsBetter !== null && fell !== higherIsBetter)
    return "Why it improved";
  return fell ? "Why it dropped" : "Why it rose";
}

// A recorded release's id, which a comparison around it can name.
const MARKER_ID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const dayKey = (value) => {
  const at = Date.parse(value);
  return Number.isFinite(at) ? new Date(at).toISOString().slice(0, 10) : null;
};

// The chart draws a dashed line for every group after the first. Only the
// releases this topic is clearly worse on are drawn, each on the day it
// shipped. The groups carry no counts, so the chart keeps its before and
// after reading instead of a per-version comparison.
// `opener(item)` gives a release's way into its explanation, or null.
function releaseMarker(markers, series, opener = () => null) {
  if (!Array.isArray(markers) || series.length < 2) return null;
  const days = new Map(series.map((point) => [dayKey(point.day), point.day]));
  const seen = new Set();
  const releases = [];
  markers.forEach((item) => {
    if (!item?.attributed) return;
    const day = days.get(dayKey(item.at));
    if (!day || seen.has(day)) return;
    seen.add(day);
    const onOpen = opener(item);
    releases.push({
      date: day,
      label: item.name || "Release",
      ...(onOpen ? { onOpen } : {}),
    });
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
            gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,260px),1fr))",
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

// One conversation, read in full. Once it loads, its footer moves it out of
// this topic (for people who can change topics, and only when it is in this
// topic) and opens it in Observe.
function Transcript({
  projectId,
  lens,
  id,
  close,
  topicId,
  topicName,
  unitOne = "session",
  canEdit = false,
  onRemove,
}) {
  const query = useTranscript(projectId, id, lens);
  const [removing, setRemoving] = useState(false);
  // A conversation with no stored transcript is a 404: there is nothing to
  // retry, so it reads as the empty state, with the server's message.
  const gone =
    query.isError &&
    Number(query.error?.statusCode ?? query.error?.response?.status) === 404;
  const loaded = Boolean(query.data) && !query.isError && !query.isLoading;
  const removable =
    loaded && canEdit && Boolean(onRemove) && query.data.topic?.id === topicId;
  const observe = loaded
    ? query.data.links?.session_url || query.data.links?.trace_url
    : null;
  const remove = async () => {
    if (removing) return;
    setRemoving(true);
    const done = await onRemove({ unit_id: id });
    setRemoving(false);
    if (done) close();
  };
  return (
    <SideDrawer
      open
      onClose={close}
      PaperProps={{ "aria-label": "Conversation", sx: { p: 2.5 } }}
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
      {(removable || observe) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          gap={1}
          sx={{ mt: "auto", pt: 2 }}
        >
          {removable && (
            <Tooltip
              arrow
              describeChild
              title={`Moves this ${unitOne} out of ${topicName}. You can undo it from the message that follows.`}
            >
              <Button
                color="inherit"
                size="small"
                disabled={removing}
                onClick={remove}
              >
                Remove from topic
              </Button>
            </Tooltip>
          )}
          {observe && (
            <Button
              component={RouterLink}
              to={observe}
              variant="outlined"
              color="inherit"
              size="small"
            >
              Open in Observe
            </Button>
          )}
        </Stack>
      )}
    </SideDrawer>
  );
}
Transcript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  close: PropTypes.func.isRequired,
  // The topic whose page this is: Remove from topic shows only for a
  // conversation in it.
  topicId: PropTypes.string,
  topicName: PropTypes.string,
  unitOne: PropTypes.string,
  canEdit: PropTypes.bool,
  // Moves the conversation out; resolves truthy once moved.
  onRemove: PropTypes.func,
};

// A metric's change chip. It opens the explanation saved for the move
// (`to`, with `state` so the explainer's crumbs lead back here), or, where
// only a change fits by timing, starts one (`onStart`); its tooltip then
// names the cause and how sure ("See why this changed: Prompt v2.4 ·
// Likely"). Otherwise it is text.
function ChangeChip({ change, to, state = null, why = null, onStart = null }) {
  let link = { component: "span" };
  if (to) link = { component: RouterLink, to, state, clickable: true };
  else if (onStart) link = { component: "button", onClick: onStart };
  const opens = Boolean(to || onStart);
  return (
    <Tooltip
      arrow
      title={opens ? `${change.tip}. ${seeWhyTip(why)}` : change.tip}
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
  state: PropTypes.object,
  /** The lookup ref behind the chip: the cause and how sure. */
  why: PropTypes.object,
  onStart: PropTypes.func,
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
  // The filter panel's place: the Filter pill, a chip, "+" or Edit filters.
  const [filterAnchor, setFilterAnchor] = useState(null);
  // A voice project filters its calls by their own fields.
  const voice = useOutletContext()?.project?.source === SIMULATOR_SOURCE;
  const [initial] = useState(() => reportWindow("14", Date.now()));
  const start = params.get("start") || initial.start;
  const end = params.get("end") || initial.end;
  // The preset whose window this is (Yesterday, not Past 24h, for a whole
  // day before today).
  const shownPeriod = periodOfWindow(start, end);
  const current = PERIODS.find((period) => period.id === shownPeriod);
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
            units={config.data?.unit_label}
            voice={voice}
            anchor={filterAnchor}
            onAnchor={setFilterAnchor}
          />
        </TopicsActionSlot>
      </Box>
      {filters.length > 0 && (
        <Box sx={{ px: { xs: 1.5, sm: 3 }, pt: 1.5 }}>
          <ScopeChips
            rows={rows}
            filters={filters}
            onApply={applyRows}
            onAnchor={setFilterAnchor}
          />
        </Box>
      )}
      <ScopedTopic
        key={cohort ?? "all"}
        cohort={cohort}
        filters={filters}
        start={start}
        end={end}
        onEditFilters={setFilterAnchor}
        onClearFilters={() => applyRows([])}
      />
    </>
  );
}

function ScopedTopic({
  cohort,
  filters,
  start,
  end,
  onEditFilters,
  onClearFilters,
}) {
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
  // The overview row's ⋯ › Explain in Reports opens this page with
  // ?action=report: once the topic has read, its sessions go to a new
  // report as this page's own New report sends them. `startReport` is set
  // below, on each render that has the topic.
  const startReport = useRef(null);
  const asksReport = params.get("action") === "report";
  useEffect(() => {
    if (!asksReport || !startReport.current) return;
    const next = new URLSearchParams(params);
    next.delete("action");
    setParams(next, { replace: true });
    startReport.current();
  }, [asksReport, data, params, setParams]);
  // The conversations moved out of this topic here, each with its undo:
  // their cards say so until the page is left.
  const [moved, setMoved] = useState({});
  const backParams = new URLSearchParams({ lens, measure, compare });
  if (cohort) backParams.set("cohort", cohort);
  const days = (Date.parse(range.end) - Date.parse(range.start)) / DAY;
  const backPeriod = periodOfWindow(range.start, range.end);
  if (backPeriod) backParams.set("days", backPeriod);
  const back =
    paths.dashboard.insightsHub.overview(projectId) + "?" + backParams;
  const lensName =
    (config.data?.lenses ?? []).find((item) => item?.id === lens)?.name || lens;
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
  const units = data.unit_label?.many || "sessions";
  // One change to this lens's topics, applied at once with an Undo.
  const edit = (body, options = {}) =>
    runTopicEdit({ client, projectId, lens, body, ...options });
  const unmerge = () =>
    edit(
      { op: "unmerge", topic_ids: [topic.id] },
      { message: `"${topic.name}" is its own topic again.` },
    );
  // The filters leave this topic no sessions: say so, with a way to change
  // them, rather than draw empty charts.
  if (cohort && topic.sessions === 0 && onEditFilters)
    return (
      <Box sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
        <NoMatches
          many={units}
          note={data.filters_note}
          onEdit={onEditFilters}
          onClear={onClearFilters}
        />
      </Box>
    );
  if (topic.merged_into)
    return (
      <Alert
        severity="info"
        sx={{ m: 3 }}
        action={
          canRun ? (
            <Button color="inherit" size="small" onClick={unmerge}>
              Unmerge
            </Button>
          ) : undefined
        }
      >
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
  // Where Ask and Reports lead back to, and the question Ask starts with.
  const backToTopic = {
    label: "Back to topic",
    href: path(topic.id),
    from: `From topic: ${topic.name}`,
  };
  // Written from the topic's reported cause when Topics found one, as the
  // topic's other hand-offs write it; else whether its requests resolved.
  const cause = cohort ? "" : String(topic.root_cause?.text || "").trim();
  const askQuestions = [
    {
      answerType: "yes_no",
      question: cause
        ? checkQuestion({ name: topic.name, insight: { root_cause: cause } })
        : `Was the request for “${topic.name}” resolved?`,
    },
  ];
  // Starts an explanation of a move that fits a change by timing (the
  // lookup's `create` body) and opens it, leading back to this topic.
  const startWhy = async (body) => {
    if (busy) return;
    setBusy(true);
    try {
      const started = await startExplanation(body);
      if (started?.id) {
        navigate(paths.dashboard.insightsHub.why(projectId, started.id), {
          state: {
            from: "topics",
            subject: { topic: true, name: topic.name, lens },
          },
        });
      }
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't explain this change." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  // A release line's label on the chart opens its explanation: a recorded
  // release (a marker id) explains the topic before against after it, for
  // those who can start one; any other opens the explanation saved for the
  // topic's move, when there is one.
  const openRelease = (item) => {
    if (!why.on || cohort) return null;
    const body = MARKER_ID.test(String(item?.id ?? ""))
      ? releaseCompareRequest({
          projectId,
          topicId,
          lens,
          measure,
          markerId: item.id,
          start: range.start,
          end: range.end,
        })
      : null;
    if (body && canRun) return () => startWhy(body);
    if (whyHref) return () => navigate(whyHref, { state: whyState });
    return null;
  };
  const writtenFrom = cause ? "root_cause" : "resolution";
  // The answer you want less of: the cause showing, or not resolving.
  const problem = cause ? "Yes" : "No";
  const handoff = async (ask) => {
    if (busy) return;
    setError(null);
    // With no filters, Ask reads the whole topic in this date range: the
    // server finds its sessions, so no list of ids caps how many it reads.
    // Ask reads "7D" or "30D" as the last 7 or 30 days, so they go only for
    // a range that ends about now; any other range goes as its exact dates.
    if (ask && !cohort) {
      const endsNow = Math.abs(Date.now() - Date.parse(range.end)) < HOUR;
      const preset = days === 7 ? "7D" : days === 30 ? "30D" : null;
      navigate(
        askLink(
          projectId,
          {
            unit: data.unit,
            topic: {
              lens,
              topicId: topic.id,
              name: topic.name,
              total: topic.sessions,
            },
            dateOption: preset && endsNow ? preset : "Custom",
            window: [range.start, range.end],
            label: topic.name,
            source: "Topics",
            back: backToTopic,
            questions: askQuestions,
            writtenFrom,
            problem,
          },
          { target: "hub" },
        ),
      );
      return;
    }
    setBusy(true);
    const controller = new AbortController();
    active.current = controller;
    try {
      // Filters narrow the topic to sessions only their ids name: Ask takes
      // as many as one hand-over can carry, a report as many as it reads.
      const selected = await fetchTopicUnits(
        projectId,
        topicId,
        { ...range, limit: ask ? MAX_HANDOVER : REPORT_HANDOVER },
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
      // When only the newest go, the label says so. Reports already leads
      // with the count handed over, so its label adds only the topic's
      // size; Ask names both.
      const newest = selected.truncated && topic.sessions > population.length;
      const of = !newest
        ? ""
        : ask
          ? ` · newest ${formatCount(population.length)} of ${formatCount(topic.sessions)}`
          : ` · newest of ${formatCount(topic.sessions)}`;
      const base = {
        unit: data.unit,
        population,
        label: `${topic.name}${of}`,
        source: "Topics",
        back: backToTopic,
      };
      navigate(
        ask
          ? askLink(
              projectId,
              { ...base, questions: askQuestions, writtenFrom, problem },
              { target: "hub" },
            )
          : insightsReportLink(
              projectId,
              {
                ...base,
                // As the design words a report from a topic, and its banner.
                question: explainQuestion(lens, topic.name),
                back: {
                  ...backToTopic,
                  from: `From Topics: ${data.lens?.name || lens} · ${topic.name}`,
                },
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
  // What ?action=report starts (above), for those who may start runs (as the
  // ⋯ menu's New report): nothing for a topic with no sessions.
  startReport.current =
    canRun && topic.sessions > 0 ? () => handoff(false) : null;
  // The ⋯ menu's changes, each with its message, where the page goes after
  // it, and where Undo brings it back.
  const editTopic = (body, extra = {}) => {
    switch (body.op) {
      case "rename":
        return edit(body, { message: `Renamed to "${body.name}" everywhere.` });
      case "merge":
        return edit(body, {
          message: `Merged "${topic.name}" into "${extra.target?.name ?? ""}". Its ${units} count there now.`,
          onDone: () => navigate(path(body.into)),
          onUndone: () => navigate(path(topicId)),
        });
      case "split":
        return edit(body, {
          message: `Split into ${body.parts.length} topics. They sort the last 30 days.`,
          onDone: () => navigate(back),
        });
      case "hide":
        return edit(body, {
          message: `Hid "${topic.name}". Its ${units} still count in the totals.`,
          onDone: () => navigate(back),
          onUndone: () => navigate(path(topicId)),
        });
      case "unhide":
        return edit(body, {
          message: `"${topic.name}" is back in the Topics list.`,
        });
      default:
        return edit(body, { message: "Change saved." });
    }
  };
  const showTopic = () => editTopic({ op: "unhide", topic_ids: [topic.id] });
  // Alert me / Edit alert, and the Alert on chip, open the one alert editor
  // in Close the loop.
  const openAlert = () => {
    const next = new URLSearchParams(params);
    next.set("action", "watch");
    setParams(next, { replace: true });
  };
  const alertable = canRun && !cohort && topic.sessions > 0;
  // Moving a conversation out keeps the cards in place (their read is left
  // as it is) so its card can say "Moved out" while the counts refresh.
  const forget = (unitId) =>
    setMoved((current) => {
      const next = { ...current };
      delete next[unitId];
      return next;
    });
  const removeConversation = (item) =>
    edit(
      { op: "move_session", unit_ids: [item.unit_id] },
      {
        message: `Moved out of "${topic.name}".`,
        skip: ["sessions"],
        onDone: (result) =>
          setMoved((current) => ({
            ...current,
            [item.unit_id]: result?.undo?.edit_id || true,
          })),
        onUndone: () => forget(item.unit_id),
      },
    );
  const undoMove = (unitId) => {
    const editId = moved[unitId];
    if (typeof editId !== "string") return;
    undoTopicChange({
      client,
      projectId,
      lens,
      editId,
      onUndone: () => forget(unitId),
    });
  };
  const listLens = (config.data?.lenses ?? []).some(
    (item) => item?.id === lens && item?.mode === "list",
  );
  // A saved explanation opens directly; with filters on, the header offers a
  // new one for the filtered sessions instead. Both need explanations on.
  const explains = why.on && !cohort;
  const whyHref =
    explains && topic.why?.explanation_id && topic.why.clickable !== false
      ? paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id)
      : null;
  const chips = headerChips(topic, data.alert);
  // The explainer opened from here leads back to this topic, under Topics.
  const whyState = {
    from: "topics",
    subject: { topic: true, name: topic.name, lens },
  };
  const strip = (data.metrics ?? []).map((cell) => {
    const change = changeOf(cell, against);
    const explained =
      explains && change?.moved && cell.why?.explanation_id
        ? paths.dashboard.insightsHub.why(projectId, cell.why.explanation_id)
        : undefined;
    // A change that fits by timing, with no explanation saved: the chip
    // starts one, for those who can.
    const create =
      explains &&
      canRun &&
      change?.moved &&
      !explained &&
      cell.why?.clickable === true &&
      cell.why.create &&
      typeof cell.why.create === "object"
        ? cell.why.create
        : null;
    return {
      key: cell.id,
      label: cell.label,
      value: metric(cell.value, cell.unit),
      tooltip: cell.hint || undefined,
      hint: change ? (
        <ChangeChip
          change={change}
          to={explained}
          state={whyState}
          why={cell.why}
          onStart={create ? () => startWhy(create) : null}
        />
      ) : undefined,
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
            marker={releaseMarker(data.markers, dailyResolution, openRelease)}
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
              {value?.label || measure.replaceAll("_", " ")} · last {seriesDays}{" "}
              days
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
    // The map reads through the query client, as the page's other reads.
    // A subtopic and the catch-all topic have no cluster of their own. It
    // follows the topic's conversations, as in the design.
    map: client &&
      !topic.parent_id &&
      topic.name?.trim().toLowerCase() !== "other" && (
        <TopicMap
          projectId={projectId}
          lens={lens}
          topicId={topicId}
          range={range}
          sorting={Boolean(topic.sorting)}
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
        <Box sx={{ flex: "1 1 auto" }} />
        <Stack direction="row" alignItems="center" gap={1}>
          {topic.sessions > 0 &&
            (whyHref ? (
              // The cause the explanation names, and how sure, in the
              // tooltip.
              <Tooltip title={causeTip(topic.why)} arrow describeChild>
                <Button
                  component={RouterLink}
                  to={whyHref}
                  state={whyState}
                  size="small"
                  color="inherit"
                  variant="outlined"
                  startIcon={<Iconify icon="solar:stars-minimalistic-linear" />}
                  data-testid="why-topic-header"
                >
                  {whyLabel(lens, data.metrics)}
                </Button>
              </Tooltip>
            ) : (
              <TopicWhyButton
                projectId={projectId}
                topicId={topicId}
                lens={lens}
                measure={measure}
                name={topic.name}
                {...range}
              />
            ))}
          {/* Without explanations, the header keeps the design's Explain:
              a new report on the topic's sessions. */}
          {canRun && topic.sessions > 0 && !why.on && (
            <Tooltip
              title={`New report on these ${formatCount(topic.sessions)} ${units}`}
              arrow
              describeChild
            >
              <Button
                size="small"
                color="inherit"
                variant="outlined"
                disabled={busy}
                startIcon={<Iconify icon="solar:stars-minimalistic-linear" />}
                onClick={() => handoff(false)}
              >
                Explain
              </Button>
            </Tooltip>
          )}
          {canRun && topic.sessions > 0 && (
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
          )}
          <TopicMenu
            projectId={projectId}
            lens={lens}
            range={range}
            topic={topic}
            alert={data.alert}
            subtopics={data.subtopics ?? []}
            units={units}
            unitLabel={data.unit_label}
            labels={data.outcome_labels}
            listLens={listLens}
            filtered={Boolean(cohort)}
            busy={busy}
            askDenied={denied}
            onAsk={() => handoff(true)}
            onReport={() => handoff(false)}
            onAlert={openAlert}
            onEdit={editTopic}
          />
        </Stack>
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
      <TopicFacts
        topic={topic}
        configStatus={config.data?.status}
        units={units}
        chips={chips}
        onAlert={alertable ? openAlert : undefined}
      />
      {topic.hidden && (
        <Alert
          severity="info"
          action={
            canRun ? (
              <Button color="inherit" size="small" onClick={showTopic}>
                Show it
              </Button>
            ) : undefined
          }
        >
          Hidden from the Topics list. Its {units} still count in the totals.
        </Alert>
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
          <TopicConversations
            projectId={projectId}
            topicId={topicId}
            range={range}
            units={units}
            unitOne={data.unit_label?.one || "session"}
            labels={data.outcome_labels}
            open={open}
            moved={moved}
            onRemove={removeConversation}
            onUndo={undoMove}
            canEdit={canRun}
          />
          {parts.map || null}
        </>
      )}
      {example && (
        <Transcript
          projectId={projectId}
          lens={lens}
          id={example}
          close={() => open(null)}
          topicId={topicId}
          topicName={topic.name}
          unitOne={data.unit_label?.one || "session"}
          canEdit={canRun}
          onRemove={removeConversation}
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
  /** Opens the filter panel at the element given. */
  onEditFilters: PropTypes.func,
  onClearFilters: PropTypes.func,
};
