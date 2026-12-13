import { paths } from "src/routes/paths";
import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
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
import { metric, shortDay } from "../exploreModel";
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
const subtitle = { typography: "s1", color: "text.secondary" };
const DAY = 86400000;
const PAGE_SIZE = 6;

// What a change chip's tooltip compares against.
const COMPARED = {
  prev7: "the previous 7 days",
  prev30: "the previous 30 days",
};

// One conversation's outcome: its label and badge colour.
const OUTCOMES = {
  resolved: ["Resolved", "success"],
  partial: ["Partly resolved", "warning"],
  escalated: ["Escalated", "warning"],
  unresolved: ["Unresolved", "error"],
  unclear: ["Unclear", "default"],
};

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
// server names the story; anything else reads as the default.
const STORY_ORDER = {
  silent: ["bd", "time", "loop", "cause", "subs"],
  concentrated: ["loop", "bd", "time", "cause", "subs"],
  falls_short: ["loop", "bd", "time", "cause", "subs"],
  default: ["time", "loop", "cause", "bd", "subs"],
};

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

// A metric's change as a short chip: "↓ 31" for a rate (points) and
// "↑ 17%" for anything else (relative). Colour only when the server calls
// the move significant; the colour says better or worse, not up or down.
function changeOf(cell, compare) {
  if (!cell || !Number.isFinite(cell.delta)) return null;
  const points = (cell.delta_unit || cell.unit) === "pct";
  const size = Math.round(Math.abs(cell.delta) * 100);
  const down = cell.delta < 0;
  const worse = cell.higher_is_better ? down : !down;
  const moved = size > 0;
  const amount = points
    ? `${size} ${size === 1 ? "point" : "points"}`
    : `${size}%`;
  const share =
    points && cell.unit !== "pct" ? " as a share of this topic" : "";
  const against = COMPARED[compare] || "the previous period";
  const before = Number.isFinite(cell.previous)
    ? ` (${metric(cell.previous, cell.unit)} before)`
    : "";
  return {
    label: moved ? `${down ? "↓" : "↑"} ${size}${points ? "" : "%"}` : "–",
    color:
      moved && cell.significant ? (worse ? "error" : "success") : "default",
    moved,
    tip: `${moved ? `${down ? "Down" : "Up"} ${amount}${share}` : "No change"} vs ${against}${before}`,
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

function Transcript({ projectId, lens, id, close }) {
  const query = useTranscript(projectId, id, lens);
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
      {query.isError ? (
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

function Evidence({ projectId, topicId, range, open, unit }) {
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
        <Button
          size="small"
          color="inherit"
          aria-pressed={failed}
          onClick={() => {
            setFailed(!failed);
            setCursors([]);
          }}
        >
          {failed ? "Show all" : "Ended badly"}
        </Button>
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
                      label={outcome[0]}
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
                {item.broke_reply && (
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
  // reads again.
  const choosePeriod = (id) => {
    if (!PERIODS.some((period) => period.id === id)) return;
    const span = reportWindow(id, Math.floor(Date.now() / 30000) * 30000);
    const next = new URLSearchParams(params);
    next.set("start", span.start);
    next.set("end", span.end);
    next.delete("example");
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
  if (query.isLoading)
    return <Skeleton variant="rounded" sx={{ m: 3 }} height={360} />;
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
  const goal = params.has("goal") ? Number(params.get("goal")) : null;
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
      const base = {
        unit: data.unit,
        population,
        label: `${topic.name} · ${selected.truncated ? "newest " : ""}${formatCount(population.length)} ${data.unit_label.many}`,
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
    const change = changeOf(cell, compare);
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
        <DetailChart
          series={dailyResolution}
          marker={releaseMarker(data.markers, dailyResolution)}
        />
      ) : (
        entries.length > 1 && (
          <Box sx={panel}>
            <Typography component="h3" sx={{ ...titleStyle, px: 2, pt: 2 }}>
              {value?.label || measure.replaceAll("_", " ")} ·{" "}
              {Math.min(14, entries.length)}-day trend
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
            <OutcomeBar topic={sub} max={topic.sessions} />
            <Box sx={subtitle}>{metric(sub.measure?.value, unit)}</Box>
          </Box>
        ))}
      </Stack>
    ),
    bd: data.concentration?.length > 0 && (
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,260px),1fr))",
          gap: 1.5,
        }}
      >
        {data.concentration.map((group) => (
          <Stack key={group.property.key} sx={section} gap={1}>
            <Typography component="h3" sx={titleStyle}>
              {group.property.label}
            </Typography>
            {group.values.slice(0, 5).map((item, i) => (
              <Stack key={i} {...row}>
                <Typography
                  variant="s1"
                  noWrap
                  title={item.label}
                  sx={{ flex: 1 }}
                >
                  {item.label}
                </Typography>
                <Box sx={subtitle}>{formatCount(item.sessions)}</Box>
                <Typography
                  variant="s1"
                  color={item.worse ? "error.main" : "text.primary"}
                >
                  {metric(
                    item.value,
                    group.kind === "incidence" ? "pct" : unit,
                  )}
                </Typography>
              </Stack>
            ))}
            {group.note && <Box sx={subtitle}>{group.note}</Box>}
          </Stack>
        ))}
      </Box>
    ),
  };
  const order = STORY_ORDER[data.story] ?? STORY_ORDER.default;
  return (
    <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
      <Stack {...row}>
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
            {data.lens?.name || lens}
          </Link>
          <Typography
            component="span"
            variant="s1"
            color="text.primary"
            aria-current="page"
            sx={{ overflowWrap: "anywhere" }}
          >
            {topic.name}
          </Typography>
        </Breadcrumbs>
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
