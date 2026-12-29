import { paths } from "src/routes/paths";
import React, { useContext, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { QueryClientContext } from "@tanstack/react-query";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useOutletContext,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { FAB_CLEARANCE_PB } from "src/sections/common/ux/useFabGutter";
import {
  SIMULATOR_SOURCE,
  periodOfWindow,
} from "src/sections/insights-hub/insightsHubLinks";
import { HUB_DATE_PILL_WIDTH } from "src/sections/insights-hub/hubContext";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  ButtonBase,
  Chip,
  Link,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import MetricStrip from "src/components/metric-strip";
import { projectDetailQueryKey } from "src/api/project/project-detail";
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
import { useModelSwitches } from "../../why/modelSwitches";
import { FEW_ROWS, startExplanation } from "../../why/whyApi";
import {
  filteredWhyTip,
  foundNoMove,
  refLine,
  releaseCompareRequest,
  seeWhyTip,
  unfilteredTip,
} from "../../why/whyEntry";
import { useWhyInTopics } from "../../why/whyList";
import TopicsActionSlot from "../../TopicsActionSlot";
import { ALL, BADLY, partIn } from "../../conversation/useConversationWalk";
import { useTopicsConfig } from "../api/configApi";
import { useLiveRead } from "../live/liveApi";
import {
  useTopicDetail,
  fetchTopicUnits,
  topicErrorStatus,
} from "../api/topicApi";
import {
  DEFAULT_PERIOD,
  PERIODS,
  liveTopicPath,
  readingsOf,
  reportWindow,
  settledDays,
} from "../live/liveModel";
import { useLiveCohort, withoutCohort } from "../live/liveCohort";
import {
  deltaText,
  drawnDays,
  greyTip,
  metric,
  signedChange,
  windowDays,
} from "../exploreModel";
import { isTested } from "../measures";
import { panel, titleStyle } from "../TopicAttention";
import { Choice, NoMatches, ScopeChips, ScopeFilter } from "../TopicsScope";
import TopicTimeline from "../TopicTimeline";
import { DetailChart } from "../TopicDetailSummary";
import OutcomeBar, { OutcomeLegend } from "../OutcomeBars";
import {
  topicListName,
  topicSessionsLink,
  valueSlice,
} from "../topicSessionsLink";
import LiveCloseLoop from "./loop/LiveCloseLoop";
import { COUNT_KIND, fixPlanTip } from "./loop/loopModel";
import { useLoopSteps } from "./loop/useLoopSteps";
import { CLOSE_LOOP_ID } from "./CloseLoop";
import TopicConversations from "./TopicConversations";
import TopicFacts, { alertOn, headerChips, isSorting } from "./TopicFacts";
import { isUnsorted, withFoundBy } from "./topicChips";
import TopicSortingCard from "./TopicSortingCard";
import TopicMenu from "./TopicMenu";
import TopicMap from "./TopicMap";
import Breakdown from "./TopicBreakdownCard";
import OpenedConversation from "./OpenedConversation";
import WhyItHappens from "./WhyItHappens";
import TopicExploreFold from "./TopicExploreFold";
import TopicAlertView from "./TopicAlertView";
import TopicTrackDrawer from "./TopicTrackDrawer";
import {
  askCheck,
  captionRelease,
  chartPeriod,
  lineWord,
  silentTip,
  storyOrder,
} from "./topicPageModel";
import { runTopicEdit, undoTopicChange } from "./topicEdits";
import { REPORT_HANDOVER, liveReportSeed } from "../topicHandoffs";

const row = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const section = { ...panel, p: 2 };
const subtitle = { typography: "s1", color: "text.secondary" };
const DAY = 86400000;
const HOUR = 3600000;
// A little longer than a drawer's closing slide.
const DRAWER_CLOSE_MS = 320;
// How long the address waits once a conversation is opened: until its drawer
// is painted, a few frames.
const FOLLOW_MS = 50;
// Fix plan, in the page's header and in a conversation: Close the loop comes
// into view, and the keyboard goes on from there.
function goToPlan() {
  const card = document.getElementById(CLOSE_LOOP_ID);
  card?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  card?.focus?.({ preventScroll: true });
}
// How long a rename (or its Undo) shows its name over the page's reads.
const RENAME_HOLD_MS = 10000;
// The next whole hour, where the page's own windows end.
const nextHour = () => Math.ceil(Date.now() / HOUR) * HOUR;
// The addresses an Explore view opens this page with.
const EXPLORE_ACTIONS = ["explore", "evals"];
// The states ?state= previews on this page.
const TOPIC_PREVIEWS = ["loading", "error", "empty"];

// What a change chip's tooltip compares against, when the server does not
// name its compare window.
const COMPARED = {
  prev7: "the previous 7 days",
  prev30: "the previous 30 days",
};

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
// ("↑ 6%"), so every chip carries its unit. An arrow and a colour only when
// the server calls the move significant (else a sign, "+6%"); the colour
// says better or worse, not up or down. Money, time and a score are not
// tested: their change is grey, with its arrow. `row` is the topic's reading
// of its measure, for that measure's cell: it says whether it was tested.
function changeOf(cell, against, fresh = false, row = null) {
  if (!cell) return null;
  // Nothing to compare with: a topic new in this time range says so where
  // its change would be.
  if (
    fresh &&
    !Number.isFinite(cell.delta) &&
    Number.isFinite(cell.value) &&
    cell.previous == null
  )
    return {
      label: "New",
      color: "default",
      moved: false,
      tip: `New: nothing to compare with in ${against}`,
    };
  if (!Number.isFinite(cell.delta)) return null;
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
  // Money moves as a share of what it was ("↑ 17%"): next to "$0.06" a
  // difference in fractions of a cent can't be read off the values.
  const label = points
    ? deltaText(cell.delta, "pct")
    : amountMoved != null && cell.unit !== "usd"
      ? deltaText(amountMoved, cell.unit)
      : `${down ? "↓" : "↑"} ${size}%`;
  const tested = isTested(row, points ? "pct" : cell.unit);
  // A count is no measure: how many sessions there were has a rule of its own.
  const amounts = !tested && cell.unit !== "count";
  const proven = moved && Boolean(cell.significant) && !amounts;
  const arrow = proven || amounts;
  const tip = `${moved ? `${down ? "Down" : "Up"} ${amount}${share}` : "No change"} vs ${against}${before}`;
  // The page calls a change of its own rates one from 3 points; that of the
  // topic's measure is judged as its row in the list is. Of a count, whose
  // rule is another (Grew, Fewer), the tip says the figures alone.
  const why =
    moved &&
    !proven &&
    (tested || amounts) &&
    greyTip(
      { delta: cell.delta, q: row?.q, significant: false },
      points ? "pct" : cell.unit,
      row ? undefined : 0.03,
    );
  return {
    label: moved ? (arrow ? label : signedChange(label)) : "–",
    color: proven ? (worse ? "error" : "success") : "default",
    moved,
    tip: why ? `${tip}. ${why}` : tip,
  };
}

// The header's way into an explanation that already exists. A move for the
// better reads "Why it improved", as on the landing; a move for the worse
// keeps its literal words. With no direction known, the move is named as it
// went. On the short lens fewer sessions falling short is the better way. One
// that found no move is offered as the question its page asks.
function whyLabel(lens, metrics, why) {
  if (foundNoMove(why)) return "Did it change?";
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

// Whether the topic's saved explanation is about this release: its cause
// names the release, or it is the only release the chart draws.
function savedIsAbout(saved, item, markers) {
  if (!saved?.explanation_id || !item) return false;
  const label = item.name ?? "";
  const name = String(label).trim().toLowerCase();
  const cause = String(saved.cause ?? "").toLowerCase();
  if (name && cause.includes(name)) return true;
  const drawn = (markers ?? []).filter((marker) => marker?.attributed);
  return drawn.length === 1 && drawn[0].id === item.id;
}

const dayKey = (value) => {
  const at = Date.parse(value);
  return Number.isFinite(at) ? new Date(at).toISOString().slice(0, 10) : null;
};

// A change marked as expected, as the project's charts name its break.
const EXPECTED_KIND = "expected";
const expectedLabel = (name) =>
  name ? `${name} · marked as expected` : "Marked as expected";

// The chart draws a dashed line for every group after the first. Only the
// releases this topic is clearly worse on are drawn, each on the day it
// shipped, and every change marked as expected, as a break named so, as is a
// model that took another's place (`switches`, useModelSwitches): it reached
// every topic that day. The groups carry no counts, so the chart keeps its
// before and after reading instead of a per-version comparison.
// `opener(item)` gives a release's way into its explanation, or null.
function releaseMarker(markers, series, opener = () => null, switches = []) {
  if (series.length < 2) return null;
  const days = new Map(series.map((point) => [dayKey(point.day), point.day]));
  const seen = new Set();
  const releases = [];
  (Array.isArray(markers) ? markers : []).forEach((item) => {
    const expected = item?.kind === EXPECTED_KIND;
    if (!item?.attributed && !expected) return;
    const day = days.get(dayKey(item.at));
    if (!day || seen.has(day)) return;
    seen.add(day);
    const onOpen = expected ? null : opener(item);
    releases.push({
      date: day,
      label: expected ? expectedLabel(item.name) : item.name || "Release",
      // A recorded release: its label names its day, not when a sample
      // first saw it.
      release: true,
      // Drawn as a break, never credited for the move in the caption.
      ...(expected ? { expected: true } : {}),
      ...(onOpen ? { onOpen } : {}),
    });
  });
  switches.forEach((change) => {
    const day = days.get(dayKey(new Date(change.t).toISOString()));
    if (!day) return;
    // A day already marked names both.
    const marked = releases.find((item) => item.date === day);
    if (marked) marked.label = `${marked.label} + ${change.name}`;
    else {
      releases.push({
        date: day,
        label: change.name,
        release: true,
        expected: true,
      });
    }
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

// "Topics / Not found": a topic this project doesn't have.
function TopicNotFound({ back, projectName }) {
  return (
    <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
      <Breadcrumbs
        aria-label="Breadcrumb"
        separator="/"
        sx={{
          typography: "s1",
          "& .MuiBreadcrumbs-separator": { mx: 0.75, color: "text.disabled" },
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
        <Typography
          component="span"
          variant="s1"
          color="text.primary"
          aria-current="page"
        >
          Not found
        </Typography>
      </Breadcrumbs>
      <EmptyState
        variant="no-results"
        icon="solar:widget-4-linear"
        title={`This topic is not in ${projectName || "this project"}`}
        description="It may belong to another project, or it was removed."
        action={
          <Button
            component={RouterLink}
            to={back}
            size="small"
            variant="outlined"
            color="inherit"
          >
            Back to Topics
          </Button>
        }
      />
    </Stack>
  );
}
TopicNotFound.propTypes = {
  back: PropTypes.string.isRequired,
  projectName: PropTypes.string,
};

// A metric's change chip. It opens the explanation saved for the move
// (`to`, with `state` so the explainer's crumbs lead back here), or, where
// only a change fits by timing, starts one (`onStart`); its tooltip then
// names the cause and how sure ("See why this changed: Prompt v2.4 ·
// Likely"). Otherwise it is text. Under filters (`unfilteredUnits`, the
// units it counts) it adds that the explanation covers all of them.
function ChangeChip({
  change,
  to,
  state = null,
  why = null,
  onStart = null,
  unfilteredUnits = null,
}) {
  let link = { component: "span" };
  if (to) link = { component: RouterLink, to, state, clickable: true };
  else if (onStart) link = { component: "button", onClick: onStart };
  const opens = Boolean(to || onStart);
  const whyTip =
    to && unfilteredUnits
      ? filteredWhyTip(why, unfilteredUnits)
      : seeWhyTip(why);
  return (
    <Tooltip arrow title={opens ? `${change.tip}. ${whyTip}` : change.tip}>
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
  /** With filters on, the units the explanation covers all of. */
  unfilteredUnits: PropTypes.string,
};

/**
 * The topic page's filter panel count: `{matched, total, many}` from the
 * filtered read of the project's units, `{pending: true}` while it reads,
 * null with no filters (or when the read gave no totals).
 */
function topicPanelCount(filtered, read, many) {
  if (!filtered) return null;
  if (read?.isLoading || (read?.isFetching && !read?.data))
    return { pending: true };
  const totals = read?.data?.totals;
  if (!totals) return null;
  return {
    matched: totals.matched_sessions,
    total: totals.sessions,
    many: read.data.unit_label?.many || many,
  };
}

// Reads the filtered count for the filter panel's footer and hands it up;
// it draws nothing. Mounted only under a query client.
function ScopeCountRead({ params, enabled, many, onCount }) {
  const read = useLiveRead("overview", params, enabled);
  const count = JSON.stringify(topicPanelCount(enabled, read, many));
  useEffect(() => {
    onCount(JSON.parse(count));
  }, [count, onCount]);
  return null;
}

ScopeCountRead.propTypes = {
  /** The overview read's scope: project, lens, window and filters. */
  params: PropTypes.object.isRequired,
  enabled: PropTypes.bool,
  /** What the project counts, plural. */
  many: PropTypes.string,
  onCount: PropTypes.func.isRequired,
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
  // A link without a window opens on the Topics list's own default period
  // (Past 7D), so a topic shows the numbers of the row it came from. Windows
  // end on the next whole hour, as the Topics list's do, so a topic opened
  // again within the hour is read from the server's copy.
  const [initial] = useState(() => reportWindow(DEFAULT_PERIOD, nextHour()));
  const start = params.get("start") || initial.start;
  const end = params.get("end") || initial.end;
  // The filter panel's footer counts what the filters keep of the project's
  // units in this window ("752 / 8,410"), as the Topics list's panel does:
  // the same read, kept from the list when it was just shown. Some embeds
  // have no query client: then there is no read, and no count.
  const client = useContext(QueryClientContext);
  const [scopeCount, setScopeCount] = useState(null);
  const compare = params.get("compare");
  const scopeParams = {
    project_id: projectId,
    lens,
    start,
    end,
    filters,
    ...(compare && { compare }),
  };
  // The preset whose window this is (Yesterday, not Past 24h, for the whole
  // day before today); a window that has ended since shows its dates.
  const shownPeriod = periodOfWindow(start, end);
  const current = PERIODS.find((period) => period.id === shownPeriod);
  const periods = current
    ? PERIODS
    : [
        {
          id: "custom",
          label: windowDays(start, end),
          disabled: true,
        },
        ...PERIODS,
      ];
  // A new window or a new set of filters is a new address, so the topic
  // reads again. The goal the Topics list suggested was set for its own
  // window and filters, so it does not carry over to new ones.
  const choosePeriod = (id) => {
    if (!PERIODS.some((period) => period.id === id)) return;
    const span = reportWindow(id, nextHour());
    const next = new URLSearchParams(params);
    next.set("start", span.start);
    next.set("end", span.end);
    next.delete("example");
    next.delete("only");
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
      next.delete("only");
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
        This selection is unavailable. Filters stay in the tab they were set in,
        until it is reloaded.{" "}
        <Link component={RouterLink} to={{ search: withoutCohort(params) }}>
          Open the whole topic
        </Link>
        {" · "}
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
            minWidth={HUB_DATE_PILL_WIDTH}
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
            matchCount={filters.length > 0 ? scopeCount : null}
          />
        </TopicsActionSlot>
      </Box>
      {client && (
        <ScopeCountRead
          params={scopeParams}
          enabled={filters.length > 0}
          many={config.data?.unit_label?.many || "sessions"}
          onCount={setScopeCount}
        />
      )}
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
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const range = { start, end, ...(cohort ? { cohort, filters } : {}) };
  const why = useWhyInTopics();
  const switches = useModelSwitches(why.on ? projectId : null);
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
    lens,
  });
  const data = query.data;
  // A rename shows at once in the title and the crumb ({id, name}), not
  // once the page's re-read returns; Undo or a failed rename takes it back.
  // It holds for RENAME_HOLD_MS whatever the reads say (a read that left
  // before an Undo can land after a fresher one and put the undone name
  // back for a few seconds), then until a read agrees.
  const [renamed, setRenamed] = useState(null);
  const readName = data?.topic?.name;
  useEffect(() => {
    if (!renamed?.held) return undefined;
    const release = () =>
      setRenamed((now) => (now === renamed ? { ...now, held: false } : now));
    const timer = setTimeout(release, RENAME_HOLD_MS);
    return () => clearTimeout(timer);
  }, [renamed]);
  useEffect(() => {
    if (renamed && !renamed.held && readName === renamed.name) setRenamed(null);
  }, [readName, renamed]);
  const topic =
    data?.topic && renamed?.id === data.topic.id
      ? { ...data.topic, name: renamed.name }
      : data?.topic;
  // No provider in some embeds; then the page simply has no earlier read.
  const client = useContext(QueryClientContext);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const canRun = useCanStartRuns();
  const denied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  // The steps Close the loop shows, so the Fix plan button counts the same.
  const loopSteps = useLoopSteps({
    projectId,
    route: data?.route ?? null,
    askDenied: denied,
  });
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
    // A report started elsewhere may bring its own question ("Why is
    // Refund status worse on Prompt v2.4?", from Who is hit hardest).
    const question = params.get("question");
    const next = new URLSearchParams(params);
    next.delete("action");
    next.delete("question");
    setParams(next, { replace: true });
    startReport.current(question);
  }, [asksReport, data, params, setParams]);
  // An Explore view opens this page with ?action=explore (or =evals, from
  // Evals vs users): the Explore fold opens, at the evals view for the
  // latter. Kept once, then taken off the address.
  const action = params.get("action");
  const asksExplore = EXPLORE_ACTIONS.includes(action);
  const [exploreFocus] = useState(asksExplore ? action : null);
  useEffect(() => {
    if (!asksExplore) return;
    const next = new URLSearchParams(params);
    next.delete("action");
    setParams(next, { replace: true });
  }, [asksExplore, params, setParams]);
  // The row's ⋯ › Rename, merge or split… opens this page with ?action=edit:
  // the ⋯ menu opens on its changes once the topic has read.
  const [editing, setEditing] = useState(false);
  const asksEdit = params.get("action") === "edit" && Boolean(data?.topic);
  useEffect(() => {
    if (!asksEdit) return;
    const next = new URLSearchParams(params);
    next.delete("action");
    setParams(next, { replace: true });
    setEditing(true);
  }, [asksEdit, params, setParams]);
  // The transcript's "Fix plan →": the drawer closes first and gives focus
  // back to the card that opened it, which would undo a scroll made at the
  // click. The scroll waits until the drawer has gone.
  const fixPlanPending = useRef(false);
  const openExample = params.get("example");
  useEffect(() => {
    if (openExample || !fixPlanPending.current) return undefined;
    fixPlanPending.current = false;
    const timer = setTimeout(goToPlan, DRAWER_CLOSE_MS);
    return () => clearTimeout(timer);
  }, [openExample]);
  // The conversations moved out of this topic here, each with its undo:
  // their cards say so until the page is left.
  const [moved, setMoved] = useState({});
  // Where the open conversation was opened from (`open` below).
  const [readFrom, setReadFrom] = useState({ row: null, times: 0 });
  // Shows one before the address names it, and the wait until it does.
  const opener = useRef(null);
  const latestOpen = useRef(null);
  const following = useRef(null);
  useEffect(() => () => clearTimeout(following.current), []);
  // A step was added to the history for one, and this page is not drawn with
  // its address yet: Next replaces that step, and closing takes it back.
  const stepping = useRef(false);
  useEffect(() => {
    stepping.current = false;
  }, [openExample]);
  // The read-only alert view the Alert on chip opens.
  const [alertView, setAlertView] = useState(false);
  // The Track drawer Alert me and Edit alert open.
  const [tracking, setTracking] = useState(false);
  const backParams = new URLSearchParams({ lens, measure, compare });
  if (cohort) backParams.set("cohort", cohort);
  const days = (Date.parse(range.end) - Date.parse(range.start)) / DAY;
  const backPeriod = periodOfWindow(range.start, range.end);
  if (backPeriod) backParams.set("days", backPeriod);
  else {
    backParams.set("start", range.start);
    backParams.set("end", range.end);
  }
  const back =
    paths.dashboard.insightsHub.overview(projectId) + "?" + backParams;
  const lensName =
    (config.data?.lenses ?? []).find((item) => item?.id === lens)?.name || lens;
  // ?state=loading|error|empty previews the page's own states, as the hub's
  // other pages do; Retry on the error preview leaves the preview.
  const preview = TOPIC_PREVIEWS.includes(params.get("state"))
    ? params.get("state")
    : null;
  const endPreview = () => {
    const next = new URLSearchParams(params);
    next.delete("state");
    setParams(next, { replace: true });
  };
  if (preview === "error")
    return (
      <Stack sx={{ m: 3 }} gap={2}>
        <Link component={RouterLink} to={back}>
          Back to Topics
        </Link>
        <ErrorState title="This topic is unavailable" onRetry={endPreview} />
      </Stack>
    );
  if (preview === "empty")
    return (
      <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
        <Crumbs back={back} lensName={lensName} />
        <EmptyState
          variant="no-results"
          icon="solar:widget-4-linear"
          title="No sorted sessions in this time range"
          description="Pick a longer time range, or check back once new sessions are sorted."
        />
      </Stack>
    );
  // While the topic reads, the way back and its name (when an earlier read
  // knows it) show at once; only the numbers and sections wait.
  if (query.isLoading || preview === "loading") {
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
  // A topic the server doesn't know in this project (a 404, or another
  // lens's topic) is not found: there is nothing to retry. Any other failure
  // keeps Retry.
  const notFound = query.isError
    ? topicErrorStatus(query.error) === 404
    : !topic || topic.id !== topicId || topic.lens !== lens;
  if (notFound) {
    // The hub frame has read the project already: its name is in the cache.
    const project = client?.getQueryData(projectDetailQueryKey(projectId));
    return (
      <TopicNotFound back={back} projectName={project?.data?.result?.name} />
    );
  }
  if (query.isError)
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
  // The list the topic's sessions open in (Sessions, or Trace for a
  // project read by traces), filtered to a topic or one of its sub-topics,
  // with a way back to this page.
  const listName = topicListName(data.unit);
  const sessionsOf = (id, name) =>
    topicSessionsLink({
      projectId,
      unit: data.unit,
      lens,
      topicId: id,
      name,
      back: path(topicId),
      range,
    });
  const allSessions = sessionsOf(topic.id, topic.name);
  const openAll = allSessions
    ? {
        to: allSessions,
        tip: `Open all ${formatCount(topic.sessions)} in ${listName}`,
      }
    : null;
  // A Which groups bar opens its group's sessions of this topic ("Prompt
  // version is v2.4"); a group the list can't narrow to (a number range,
  // a yes/no, filters on) opens the topic's.
  const sliceLink = (slice) =>
    topicSessionsLink({
      projectId,
      unit: data.unit,
      lens,
      topicId: topic.id,
      name: topic.name,
      back: path(topicId),
      slice,
      range,
    });
  const openValue = (property, item) => {
    const slice =
      cohort || item?.cut
        ? null
        : valueSlice(property?.key, item?.v, property?.type);
    const link = (slice ? sliceLink(slice) : null) || allSessions;
    if (link) navigate(link);
  };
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
  // A merged topic keeps its breadcrumb and name, with the design's banner:
  // where it went, a way there and, for those who may, Unmerge.
  if (topic.merged_into)
    return (
      <Stack spacing={2} sx={{ px: { xs: 1.5, sm: 3 }, py: 2 }}>
        <Crumbs back={back} lensName={lensName} name={topic.name} />
        <Typography
          component="h2"
          variant="m1"
          sx={{ fontWeight: 600, minWidth: 0, overflowWrap: "anywhere" }}
        >
          {topic.name}
        </Typography>
        <Alert
          severity="info"
          data-testid="merged-banner"
          action={
            <Stack direction="row" gap={1}>
              <Button
                color="inherit"
                size="small"
                component={RouterLink}
                to={path(topic.merged_into.id)}
              >
                Open it
              </Button>
              {canRun && (
                <Button color="inherit" size="small" onClick={unmerge}>
                  Unmerge
                </Button>
              )}
            </Stack>
          }
        >
          Merged into “{topic.merged_into.name}”. Its {units} count there now.
        </Alert>
      </Stack>
    );
  // The server's goal for this window and these filters; else the one the
  // Topics list suggested, which the address keeps only while the window
  // and filters it was set for stay.
  const listGoal = params.has("goal") ? Number(params.get("goal")) : null;
  const goal = Number.isFinite(data.goal) ? data.goal : listGoal;
  // Close the loop's goal is on the resolution rate; why it is there comes
  // with the server's goal only.
  const rateGoal =
    measure === "resolution_rate" && goal > 0 && goal <= 1 ? goal : null;
  const rateWhy =
    rateGoal != null && Number.isFinite(data.goal)
      ? data.goal_why || null
      : null;
  // Whether the topic is behind (worse than where it was or the project), as
  // the server says with its goal; undefined when it did not say.
  const goalBehind = Number.isFinite(data.goal)
    ? data.goal_behind ?? undefined
    : undefined;
  // The window the changes are measured against, as the server names it
  // ("Previous 7 days", "Same day last week").
  const comparedWith =
    data.compare?.mode !== "none" && data.compare?.label
      ? data.compare.label
      : null;
  const against = againstOf(data.compare, compare);
  const value =
    data.metrics?.find((m) => m.id === "measure") ??
    data.metrics?.find((m) => m.id === measure);
  const unit = value?.unit ?? "pct";
  const example = params.get("example");
  // A link to a conversation can name one of its turns: by its trace, with its
  // number where it is far down, or by that alone in links sent before.
  const exampleTrace = params.get("trace");
  const exampleTurn = Number(params.get("turn")) || null;
  // The part of the topic's list Next goes through stands beside it, so that a
  // reload, Back and a copied link go on in the same one.
  const examplePart = partIn(params.get("only"));
  // The drawer covers a phone, where Back is how one closes it: opening one
  // from the page adds a step to the history, going on to the next replaces
  // it, and closing takes it back. One opened by its own link has none.
  const open = (id, part = ALL) => {
    const stepped = location.state?.conversation || stepping.current;
    if (!id) {
      clearTimeout(following.current);
      opener.current?.(null);
      // Closed before the address names it.
      if (!example && !stepping.current) return;
      stepping.current = false;
    }
    if (!id && stepped) {
      navigate(-1);
      return;
    }
    const next = new URLSearchParams(params);
    if (id) next.set("example", id);
    else next.delete("example");
    if (id && part !== ALL) next.set("only", part);
    else next.delete("only");
    next.delete("turn");
    next.delete("trace");
    const adds = Boolean(id) && !example;
    setParams(next, {
      replace: !adds || stepping.current,
      state: adds ? { ...location.state, conversation: true } : location.state,
    });
    if (adds) stepping.current = true;
  };
  // Opened from the page, also while another one is open: Next goes through all
  // of them, but from the list of those that ended badly through that one.
  // `row`: what the card or list it is opened from knows of it.
  // It is on the screen first and the address follows: this page is drawn
  // again with it, for seconds on a large topic, and nothing showed until then.
  latestOpen.current = open;
  const openFromPage = (id, row, { endedBadly = false } = {}) => {
    const only = endedBadly ? BADLY : ALL;
    const times = readFrom.times + 1;
    const follow = () => {
      setReadFrom({ row: row ?? null, times });
      latestOpen.current(id, only);
    };
    if (example || !opener.current) {
      follow();
      return;
    }
    clearTimeout(following.current);
    opener.current({ id, only, row: row ?? null, openedTimes: times });
    following.current = setTimeout(follow, FOLLOW_MS);
  };
  // Where Ask and Reports lead back to, and the question Ask starts with.
  const backToTopic = {
    label: "Back to topic",
    href: path(topic.id),
    from: `From topic: ${topic.name}`,
  };
  // The yes/no question Topics wrote with the topic's root cause, else the
  // design's question for its grouping; with the names Track as topic gives
  // its Yes and No conversations.
  const check = askCheck({
    name: topic.name,
    lens,
    rootCause: cohort ? null : topic.root_cause,
    one: data.unit_label?.one || "session",
  });
  const askQuestions = [{ answerType: "yes_no", question: check.question }];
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
    // The explanation already saved for this release opens as it is: a
    // second one would only repeat it.
    if (whyHref && savedIsAbout(topic.why, item, data.markers))
      return () => navigate(whyHref, { state: whyState });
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
  const { writtenFrom, problem } = check;
  const handoff = async (ask, question = null) => {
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
            // The scope as the design names it: "Topic is Refund status ·
            // 12,480 sessions".
            label: `Topic is ${topic.name} · ${formatCount(topic.sessions)} ${units}`,
            source: "Topics",
            back: backToTopic,
            questions: askQuestions,
            writtenFrom,
            problem,
            // What Track as topic calls the Yes and the No conversations.
            trackNames: check.trackNames,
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
      if (!ask) {
        // The report the overview row's Explain in Reports starts too.
        navigate(
          insightsReportLink(
            projectId,
            liveReportSeed({
              unit: data.unit,
              selected,
              topic,
              lens,
              lensName: data.lens?.name,
              question,
              back: backToTopic,
            }),
            { target: "hub" },
          ),
        );
        return;
      }
      const population = selected.unit_ids.map((id) => ({
        id,
        time: "",
        user_id: "",
      }));
      // When only the newest go, the label says so, naming both counts.
      const newest = selected.truncated && topic.sessions > population.length;
      const of = newest
        ? ` · newest ${formatCount(population.length)} of ${formatCount(topic.sessions)}`
        : "";
      navigate(
        askLink(
          projectId,
          {
            unit: data.unit,
            population,
            label: `${topic.name}${of}`,
            source: "Topics",
            back: backToTopic,
            questions: askQuestions,
            writtenFrom,
            problem,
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
    canRun && topic.sessions > 0
      ? (question) => handoff(false, question)
      : null;
  // The ⋯ menu's changes, each with its message, where the page goes after
  // it, and where Undo brings it back.
  const editTopic = (body, extra = {}) => {
    switch (body.op) {
      case "rename":
        return edit(body, {
          message: `Renamed to "${body.name}" in Insights and in its alerts.`,
          optimistic: {
            apply: () =>
              setRenamed({ id: topic.id, name: body.name, held: true }),
            // Back to the old name at once too (Undo), until the re-read.
            revert: () =>
              setRenamed({ id: topic.id, name: topic.name, held: true }),
          },
        });
      case "merge":
        return edit(body, {
          message: `Merged "${topic.name}" into "${extra.target?.name ?? ""}". Its ${units} count there now.`,
          onDone: () => navigate(path(body.into)),
          onUndone: () => navigate(path(topicId)),
          lasting: true,
        });
      case "split":
        return edit(body, {
          message: `Split into ${body.parts.length} topics. They sort the last 30 days.`,
          onDone: () => navigate(back),
          lasting: true,
        });
      case "hide":
        return edit(body, {
          // A topic a person added is removed, not hidden: the server
          // sorts its units back (`resort` "queued").
          message: (result) =>
            result?.resort === "queued"
              ? `Removed "${topic.name}" from the Topics list.`
              : `Hid "${topic.name}". Its ${units} still count in the totals. Find it again under Edit topics.`,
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
  // A topic just added, while its last 30 days sort into it: the page is
  // its progress, with Back and Remove topic. A sort that has not counted
  // its units yet (just tracked from Ask) shows it too, never "Live".
  // A topic being split keeps its place and its numbers (its own sessions
  // and its parts') until the parts finish sorting, as the Topics list
  // shows it: its normal page, with a note, not the added-topic progress.
  const splitInto = topic.origin_ref?.split_into ?? [];
  const splitting = isSorting(topic) && splitInto.length > 0;
  const sortingNow = isSorting(topic) && !splitting;
  // An added topic that finished sorting with nothing to seed it holds no
  // session: it can be removed from the page and its ⋯ menu.
  const unsorted = isUnsorted(topic);
  const removeTopic = () =>
    edit(
      { op: "hide", topic_ids: [topic.id] },
      {
        message: topic.sessions
          ? `Removed "${topic.name}" from the Topics list.`
          : `Removed "${topic.name}". Nothing was sorted into it.`,
        onDone: () => navigate(back),
        onUndone: () => navigate(path(topicId)),
      },
    );
  // Alert me and Edit alert open the Track drawer (topic.js:661-714), which
  // holds rates and growth. A count a day is made and changed in Close the
  // loop's own Track step.
  const openAlert = (alert = data.alert) => {
    setAlertView(false);
    if (alert?.kind !== COUNT_KIND) {
      setTracking(true);
      return;
    }
    const next = new URLSearchParams(params);
    next.set("action", "watch");
    next.set("alert", alert.id);
    setParams(next, { replace: true });
  };
  const alertable =
    canRun && !cohort && (topic.sessions > 0 || Boolean(data.alert));
  // Moving a conversation out keeps the cards in place (their read is left
  // as it is) so its card can say "Removed" while the counts refresh.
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
        message: `Removed from ${topic.name}. Future sorting learns from this.`,
        lasting: true,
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
    if (typeof editId !== "string") return null;
    return undoTopicChange({
      client,
      projectId,
      lens,
      editId,
      unitIds: [unitId],
      onUndone: () => forget(unitId),
    });
  };
  const listLens = (config.data?.lenses ?? []).some(
    (item) => item?.id === lens && item?.mode === "list",
  );
  // A saved explanation opens directly. With filters on it opens as it was
  // worked out, on every session, as the design's "Why (unfiltered)": its
  // tooltip says the filters are not applied there, and the page opens with
  // them in its state, so it shows "Unfiltered". With none saved, the
  // header offers a new one for the filtered sessions. Both need
  // explanations on.
  const explains = why.on && !cohort;
  const whyHref =
    why.on && topic.why?.explanation_id && topic.why.clickable !== false
      ? paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id)
      : null;
  const unfiltered = Boolean(cohort) && Boolean(whyHref);
  const chips = withFoundBy(
    headerChips(topic, data.alert, {
      silentTip: silentTip(data.signals, units),
      units,
    }),
  );
  // The explainer opened from here leads back to this topic, under Topics.
  const whyState = {
    from: "topics",
    subject: { topic: true, name: topic.name, lens },
    ...(cohort && filters?.length ? { filters } : {}),
  };
  // A new topic has nothing before it to compare. The server says which is:
  // where the project's own sessions start in this time range too, a topic
  // first seen in it is only as old as they are.
  const fresh = compare !== "none" && (topic.chips ?? []).includes("new");
  const strip = (data.metrics ?? []).map((cell) => {
    const row = cell === value ? topic.measure : null;
    const change = changeOf(cell, against, fresh, row);
    // Under filters a saved explanation opens unfiltered, and says so.
    const explained =
      why.on && change?.moved && cell.why?.explanation_id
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
        <>
          <ChangeChip
            change={change}
            to={explained}
            state={whyState}
            why={cell.why}
            onStart={create ? () => startWhy(create) : null}
            unfilteredUnits={cohort ? units : null}
          />
          {/* What every session together did meanwhile, beside the topic's
              own change: "all sessions +65%". */}
          {cell.id === "sessions" && cell.hint && (
            <Typography
              component="span"
              variant="s3"
              color="text.secondary"
              sx={{ ml: 0.75, whiteSpace: "nowrap" }}
            >
              {cell.hint}
            </Typography>
          )}
        </>
      ) : undefined,
    };
  });
  // Today, while it holds nothing yet, is left off the chart.
  const entries = settledDays(data.series).map((d) => ({
    date: d.date,
    value: d.measure,
    sessions: d.sessions,
    // How many of them the measure was read from: an eval may have scored
    // two of forty.
    readings: readingsOf(d, d.sessions),
  }));
  // Any rate draws as the design's "<Measure> over time": its line over the
  // daily sessions (the chart's `resolution` is the measure's daily rate).
  // A day whose rate was read from only a few of them draws its volume and no
  // rate, as the explainer's chart does: one session reads 0% or 100%, which
  // the line would show as a swing.
  const isThin = (entry) =>
    entry.readings < FEW_ROWS && Number.isFinite(entry.value);
  const dailyResolution =
    unit === "pct"
      ? entries
          .filter((entry) => Number.isFinite(Date.parse(entry.date)))
          .map((entry) => ({
            day: entry.date,
            sessions: entry.sessions,
            resolution:
              !isThin(entry) &&
              Number.isFinite(entry.value) &&
              entry.value >= 0 &&
              entry.value <= 1
                ? entry.value
                : null,
            ...(isThin(entry) && { thin: true }),
          }))
      : [];
  const thinDays = dailyResolution.some((day) => day.thin);
  // Of a measure read from some of the sessions, the count that is too small
  // is theirs, not the day's.
  const fewOf = entries.some((d) => isThin(d) && d.sessions > d.readings)
    ? `${units} with a reading`
    : units;
  const marker = releaseMarker(
    data.markers,
    dailyResolution,
    openRelease,
    switches,
  );
  // What the Track drawer watches: the page's rate with its 14 days and
  // goal; on a measure that is not a rate, the topic's resolution rate.
  const resolvedShare =
    topic.sessions > 0 && Number.isFinite(topic.outcomes?.resolved)
      ? topic.outcomes.resolved / topic.sessions
      : undefined;
  const trackOn =
    unit === "pct"
      ? {
          measure,
          measureLabel: value?.label || "Resolution rate",
          higherIsBetter: value?.higher_is_better !== false,
          now: value?.value,
          goal: Number.isFinite(goal) ? goal : undefined,
          behind: goalBehind,
          series: dailyResolution,
          marker,
        }
      : { measure: "resolution_rate", now: resolvedShare };
  // An alert on this measure draws its line: "Alert below 85%".
  const alertLine =
    alertOn(data.alert) &&
    data.alert.kind === "measure_below" &&
    (data.alert.measure ?? measure) === measure &&
    Number.isFinite(data.alert.threshold)
      ? {
          value: data.alert.threshold,
          label: `Alert below ${metric(data.alert.threshold, "pct")}`,
        }
      : null;
  // The way from a conversation that broke to the topic's fix plan: the
  // suggested fix, and how many of the range ended badly, as the page's bar
  // of outcomes adds up. The page's own cards show them per day.
  const { unresolved, escalated } = topic.outcomes ?? {};
  const suggested = cohort ? "" : String(topic.root_cause?.fix || "").trim();
  const badly = Number.isFinite(unresolved)
    ? unresolved + (escalated ?? 0)
    : null;
  const fixPlan = suggested
    ? {
        fix: /[.!?]$/.test(suggested) ? suggested : `${suggested}.`,
        endedBadly: badly
          ? `${formatCount(badly)} ${badly === 1 ? data.unit_label?.one || "session" : units} of this topic ended badly in this time range.`
          : "",
        onOpen: () => {
          fixPlanPending.current = true;
          open(null);
        },
      }
    : null;
  const series = [
    {
      ...topic,
      daily: entries,
      sparkline: entries.map((d) => ({ date: d.date, value: d.sessions })),
    },
  ];
  // The topic's sessions its sub-topics leave out: the read lists every
  // sub-topic, over the same days.
  const inNoSub =
    topic.sessions -
    (data.subtopics ?? []).reduce((sum, sub) => sum + sub.sessions, 0);
  const parts = {
    time:
      dailyResolution.length > 1 ? (
        <Box>
          <DetailChart
            series={dailyResolution}
            marker={marker}
            period={chartPeriod(value, against, captionRelease(marker))}
            title={`${value?.label || "Resolution rate"} over time`}
            lineName={lineWord(measure, value?.label, data.outcome_labels)}
            threshold={alertLine}
            endpoints={false}
            volumeName={units.charAt(0).toUpperCase() + units.slice(1)}
            plotHeight={240}
            fit
            smooth
          />
          <Box sx={{ ...subtitle, mt: 0.75 }} data-testid="topic-chart-span">
            {`Daily, ${drawnDays(dailyResolution[0].day, dailyResolution.at(-1).day)}, whatever the time range`}
            {thinDays &&
              ` · days of fewer than ${FEW_ROWS} ${fewOf} are too few for a rate`}
          </Box>
        </Box>
      ) : (
        entries.length > 1 && (
          <Box sx={panel}>
            <Typography component="h3" sx={{ ...titleStyle, px: 2, pt: 2 }}>
              {`${value?.label || measure.replaceAll("_", " ")} · ${drawnDays(entries[0].date, entries.at(-1).date)}`}
            </Typography>
            <TopicTimeline
              topics={series}
              measure={{ label: value?.label || measure, unit }}
            />
          </Box>
        )
      ),
    loop: (
      <LiveCloseLoop
        projectId={projectId}
        topic={topic}
        lens={lens}
        unit={data.unit}
        units={data.unit_label || undefined}
        window={range}
        basic={basic}
        key={basic ? "errors" : "resolution"}
        goal={rateGoal}
        goalWhy={rateWhy}
        behind={rateGoal != null ? goalBehind : undefined}
        countGoal={data.count_goal ?? null}
        route={data.route ?? null}
        errors={Number.isFinite(data.errors) ? data.errors : null}
        errorsLink={cohort ? null : sliceLink({ errors: true })}
        silent={data.story === "silent" || Boolean(topic.silent_failure)}
        alert={data.alert}
        askDenied={denied}
      />
    ),
    cause: !cohort && (
      <WhyItHappens
        rootCause={topic.root_cause}
        why={topic.why}
        whyHref={whyHref}
        whyState={whyState}
        onOpenExample={(id) => openFromPage(id)}
      />
    ),
    // Each sub-topic opens its sessions in Sessions ("Topic › sub-topic");
    // one 10 points or more worse than the topic is flagged red.
    subs: data.subtopics?.length > 0 && (
      <Stack gap={0.5} sx={section} component="section" aria-label="Sub-topics">
        <Stack {...row} sx={{ mb: 0.5 }}>
          <Tooltip
            arrow
            describeChild
            title={`Bar length = ${units}, colour = how it ended. Right: ${(value?.label || "the measure").toLowerCase()}. Click a row to open them in ${listName}.`}
          >
            <Typography component="h3" sx={titleStyle}>
              Sub-topics
            </Typography>
          </Tooltip>
          <Box sx={{ flex: 1 }} />
          <OutcomeLegend
            topics={data.subtopics}
            soft
            live
            labels={data.outcome_labels}
          />
        </Stack>
        {data.subtopics.map((sub) => {
          const to = sessionsOf(sub.id, `${topic.name} › ${sub.name}`);
          return (
            <Tooltip
              key={sub.id}
              arrow
              describeChild
              placement="top-start"
              title={`Open these ${formatCount(sub.sessions)} ${units} in ${listName}`}
            >
              <ButtonBase
                component={to ? RouterLink : "div"}
                to={to || undefined}
                data-worse={sub.worse ? "true" : undefined}
                sx={{
                  display: "grid",
                  alignItems: "center",
                  gridTemplateColumns:
                    "minmax(0,1fr) auto minmax(55px,1fr) auto",
                  gap: 1,
                  textAlign: "left",
                  color: "text.primary",
                  py: 0.5,
                  px: 0.5,
                  borderRadius: "4px",
                  "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
                }}
              >
                <Typography variant="s1" title={sub.name} noWrap>
                  {sub.name}
                </Typography>
                <Box sx={subtitle}>{formatCount(sub.sessions)}</Box>
                {/* In the Topics list's colours, paler where the sub-topic is
                    not worse than the rest. */}
                <Box sx={{ minWidth: 0 }}>
                  <OutcomeBar
                    topic={sub}
                    max={topic.sessions}
                    soft
                    muted={!sub.worse}
                    labels={data.outcome_labels}
                    units={data.unit_label}
                  />
                </Box>
                <Typography
                  variant="s1"
                  color={sub.worse ? "error.main" : "text.secondary"}
                  sx={{ fontWeight: sub.worse ? 600 : 400 }}
                >
                  {metric(sub.measure?.value, unit)}
                </Typography>
              </ButtonBase>
            </Tooltip>
          );
        })}
        {inNoSub > 0 && (
          <Box sx={{ ...subtitle, px: 0.5, pt: 0.5 }}>
            {inNoSub === 1
              ? `1 ${data.unit_label?.one || "session"} is in none of them`
              : `${formatCount(inNoSub)} ${units} are in none of them`}
          </Box>
        )}
      </Stack>
    ),
    bd: (
      <Breakdown
        data={data}
        lens={lens}
        unit={unit}
        measureLabel={value?.label}
        silent={data.story === "silent"}
        scope={
          cohort
            ? null
            : { project_id: projectId, lens, measure, ...range, filters: [] }
        }
        projectId={projectId}
        topicId={topicId}
        onOpenValue={openValue}
        onOpenTopic={(item) =>
          navigate(liveTopicPath(scope, { id: item.topic_id, lens: item.lens }))
        }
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
  const order = storyOrder(data.story, lens);
  const changed = strip.some((item) => item.hint);
  return (
    <Stack
      spacing={2}
      sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: FAB_CLEARANCE_PB }}
    >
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
        {/* What the topic is about reads in the title's tooltip, as the
            design keeps it off the page. */}
        <Tooltip
          title={topic.description || ""}
          arrow
          describeChild
          placement="bottom-start"
        >
          <Typography
            component="h2"
            variant="m1"
            tabIndex={topic.description ? 0 : undefined}
            sx={{ fontWeight: 600, minWidth: 0, overflowWrap: "anywhere" }}
          >
            {topic.name}
          </Typography>
        </Tooltip>
        <Box sx={{ flex: "1 1 auto" }} />
        <Stack direction="row" alignItems="center" gap={1}>
          {topic.sessions > 0 &&
            (whyHref ? (
              // The cause the explanation names, and how sure, in the
              // tooltip, as the design's header words it: "Prompt v2.4 ·
              // Likely". Under filters it says the explanation covers every
              // session and the filters are not applied there.
              <Tooltip
                title={
                  unfiltered
                    ? unfilteredTip(topic.why, units)
                    : refLine(topic.why)
                }
                arrow
                describeChild
              >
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
                  {whyLabel(lens, data.metrics, topic.why)}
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
                // The change the page shows is against these days.
                compare={data.compare}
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
            <Tooltip
              title={fixPlanTip({
                route: data.route,
                steps: loopSteps.steps.length,
              })}
              arrow
              describeChild
            >
              <Button
                size="small"
                variant="contained"
                color="primary"
                startIcon={<Iconify icon="solar:routing-2-linear" />}
                onClick={goToPlan}
              >
                {data.route ? "Cut the cost" : "Fix plan"}
              </Button>
            </Tooltip>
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
            onAlert={() => openAlert()}
            onEdit={editTopic}
            onRemove={unsorted ? removeTopic : undefined}
            openOnMount={editing}
          />
        </Stack>
      </Stack>
      <TopicFacts
        topic={topic}
        configStatus={config.data?.status}
        coverageRate={config.data?.coverage_rate}
        units={units}
        chips={chips}
        onAlert={alertable ? () => setAlertView(true) : undefined}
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
      {splitting && (
        <Alert severity="info" data-testid="topic-splitting">
          {`Splitting into ${splitInto.length} topics. “${topic.name}” keeps its ${units} and numbers until they finish sorting.`}
        </Alert>
      )}
      {sortingNow ? (
        <TopicSortingCard
          sorting={topic.sorting}
          matched={topic.sessions}
          days={data.series ?? []}
          units={units}
          back={back}
          onRemove={canRun ? removeTopic : undefined}
        />
      ) : !topic.sessions ? (
        <>
          <Alert
            severity="info"
            action={
              unsorted && canRun ? (
                <Button color="inherit" size="small" onClick={removeTopic}>
                  Remove topic
                </Button>
              ) : undefined
            }
          >
            {unsorted
              ? `Topics couldn't match this topic to your ${units}, so nothing was sorted into it. Add it again from example ${units}, or remove it.`
              : `No sorted ${units} in this time range.`}
          </Alert>
          {/* A topic goes quiet once it is fixed: what was made for it, its
              alert above all, stays within reach. */}
          {parts.loop}
        </>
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
          {/* The header and strip read first; the sections below wait for
              the whole page, as their order follows its story. */}
          {query.partial ? (
            <Skeleton
              variant="rounded"
              height={240}
              aria-label="Loading the topic's sections"
            />
          ) : (
            <>
              {order.map((id) => (
                <React.Fragment key={id}>{parts[id] || null}</React.Fragment>
              ))}
              <TopicConversations
                projectId={projectId}
                lens={lens}
                topicId={topicId}
                range={range}
                units={units}
                unitOne={data.unit_label?.one || "session"}
                labels={data.outcome_labels}
                open={openFromPage}
                moved={moved}
                onRemove={removeConversation}
                onUndo={undoMove}
                canEdit={canRun}
                openAll={openAll}
                opened={example}
              />
              {parts.map || null}
              <TopicExploreFold
                scope={{
                  project_id: projectId,
                  lens,
                  measure,
                  start: range.start,
                  end: range.end,
                  compare,
                  filters: cohort ? filters : [],
                }}
                topicId={topicId}
                measure={{
                  id: measure,
                  unit,
                  label: value?.label,
                  higher_is_better: value?.higher_is_better,
                }}
                axes={(data.concentration ?? [])
                  .map((card) => card?.property)
                  .filter((property) => property?.key)}
                units={units}
                focus={exploreFocus}
                onOpenTopic={(item, then) => {
                  // A step of this topic's own sub-topic opens its sessions
                  // ("Topic › sub-topic"), as the Sub-topics card does.
                  const id = item.topic_id || item.id;
                  const sub = !then
                    ? (data.subtopics ?? []).find((s) => s.id === id)
                    : null;
                  const subLink = sub
                    ? sessionsOf(sub.id, `${topic.name} › ${sub.name}`)
                    : null;
                  navigate(
                    subLink ??
                      liveTopicPath(
                        scope,
                        { id, lens: item.lens || lens },
                        then ?? "explore",
                      ),
                  );
                }}
              />
            </>
          )}
        </>
      )}
      <OpenedConversation
        opener={opener}
        addressed={{
          id: example,
          only: examplePart,
          row: readFrom.row,
          openedTimes: readFrom.times,
        }}
        projectId={projectId}
        lens={lens}
        open={open}
        close={() => open(null)}
        topicId={topicId}
        topicName={topic.name}
        range={range}
        turn={exampleTurn}
        trace={exampleTrace}
        unitOne={data.unit_label?.one || "session"}
        labels={data.outcome_labels}
        canEdit={canRun}
        onRemove={removeConversation}
        moved={moved}
        onUndo={undoMove}
        listName={listName}
        openAll={openAll}
        fixPlan={fixPlan}
      />
      {alertView && (
        <TopicAlertView
          projectId={projectId}
          topic={topic}
          lensName={data.lens?.name}
          measure={measure}
          measureLabel={value?.label}
          now={value?.unit === "pct" ? value?.value : undefined}
          units={units}
          onEdit={openAlert}
          onClose={() => setAlertView(false)}
        />
      )}
      {tracking && (
        <TopicTrackDrawer
          projectId={projectId}
          topic={topic}
          lens={lens}
          {...trackOn}
          units={units}
          onView={() => setAlertView(true)}
          onClose={() => setTracking(false)}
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
