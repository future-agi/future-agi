import React, {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Skeleton,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import DesignEmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useAuthContext } from "src/auth/hooks";
import { READ_ONLY_ROLES } from "src/utils/rolePermissionMapping";
import { isUUID } from "src/utils/utils";
import { useHideFab } from "src/sections/common/ux/useFabGutter";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import { guardedNavigate } from "src/sections/common/CommandPalette/navigationGuard";
import { iterateHref } from "src/sections/common/Analysis/analysisLinks";
import { openAddData } from "src/sections/common/AddData/addDataStore";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { copyText } from "src/sections/common/ux/CopyButton";
import notify from "src/sections/common/ux/toast";
import EmptyState from "src/sections/common/ux/EmptyState";
import ErrorState from "src/sections/common/ux/ErrorState";
import {
  useLayoutPrefs,
  useOutline,
  useViewportDensity,
} from "src/sections/common/ux/oneview";
import {
  howAlignedHelp,
  stepNumbersHelp,
} from "src/sections/common/Align/milestones";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";
import TaskCompareBoundary, { useBoundaryReport } from "./TaskCompareBoundary";
import useTaskCompareState from "./useTaskCompareState";
import useWorkspaceData from "./useWorkspaceData";
import useWorkspaceActions from "./useWorkspaceActions";
import TopBar from "./TopBar";
import SummaryCard from "./SummaryCard";
import {
  firstWrongNote,
  laneNames,
  resultSummary,
  storyGrid,
  summarySentence,
  whyLine,
  differentlyLine,
} from "./storyGrid";
import TaskRail, { RAIL_COLLAPSED, RAIL_WIDTH } from "./TaskRail";
import LanePicker, { sortLaneIds } from "./LanePicker";
import LaneHeader, { VerdictChip } from "./LaneHeader";
import RunStrip from "./RunStrip";
import MapStrip from "./MapStrip";
import StepsView, { scrollStepWithin } from "./StepsView";
import InspectBody from "./RawView";
import { InspectSheet, InspectStrip, INSPECT_MIN_H } from "./InspectPanel";
import BottomDock from "./BottomDock";
import VerdictBar from "./VerdictBar";
import { NotesPanel } from "./DockPanels";
import CardsView from "./CardsView";
import TcViewMenu, { TC_VIEW_DEFAULTS } from "./TcViewMenu";
import LanesGrid, { laneTemplate, phoneLaneProps } from "./LanesGrid";
import {
  isLegacyId,
  isOffMatrixId,
  maxLanesFor,
  stepsMatchText,
  trialCaption,
  scoresDiffer,
  trialScore,
} from "./workspaceModel";
import { cellSteps, shownStepRows, stepRows } from "./stepModel";
import { depthOf, gapId, inspectTabsFor, lineId } from "./oneViewParams";
import ViewSwitch from "src/sections/common/Trajectory/ViewSwitch";
import ModalityLens from "src/sections/common/Lenses/ModalityLens";
import { lensKindOf } from "src/sections/common/Lenses/lensKind";
import useLaneGraphs from "./useLaneGraphs";
import useLaneCalls from "src/sections/common/Lenses/useLaneCalls";
import CallTurnTimeline from "src/sections/common/Lenses/CallTurnTimeline";
import { fmtMs } from "src/sections/common/format/fmt";
import { scoreWhy, voiceChangeLine, voiceWhy } from "./whyModel";
import TcGraphView from "./TcGraphView";
import SpanDetailPane from "src/components/traceDetail/SpanDetailPane";
import { inspectionOf } from "./laneEvidence";
import { useRootCauses } from "src/sections/experiment-detail/matrix/useMatrixData";
// Only the immutable-evidence refusal is shown inline; any other 409 from the
// analysis read (for example runs with no evaluator in common) still toasts.
import { isIncompleteAnalysisEvidence } from "src/api/develop/analysisEvidence";
import { fixStepHref } from "./fixStepHref";
import { canIterate } from "src/sections/experiment-detail/iterate/iterateModel";
import { spanIdsByStep } from "src/sections/common/Trajectory/trajectoryMarkers";

// The call lens with its audio lanes and 3 transcript turns (IT-R2 G4 P6).
const CALL_LENS_MIN = 520;
const PHONE_TARGET = { minHeight: 44, minWidth: 44 };
const RAIL_KEY = "fa.taskCompare.railCollapsed";
const ls = {
  get: (k) => {
    try {
      return window.localStorage.getItem(k);
    } catch {
      return null;
    }
  },
  set: (k, v) => {
    try {
      window.localStorage.setItem(k, v);
    } catch {
      /* per-viewer convenience */
    }
  },
};

function unwrapSnapshotText(text) {
  if (!text.startsWith("{")) return text;
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return text;
    }
    const inner =
      Object.keys(parsed).length === 1 &&
      parsed.values &&
      typeof parsed.values === "object" &&
      !Array.isArray(parsed.values)
        ? parsed.values
        : parsed;
    const keys = Object.keys(inner);
    if (!keys.length || !keys.every((k) => isUUID(k))) return text;
    const first = Object.values(inner).find(
      (v) => typeof v === "string" && v.trim(),
    );
    return first ? first.trim() : "";
  } catch {
    return text;
  }
}

function classicTaskDisplay(row, rowId) {
  if (!row) return row;
  const displayText = (value) => {
    const text = unwrapSnapshotText(String(value ?? "").trim());
    return text === rowId || text === row.id || isUUID(text) || isLegacyId(text)
      ? ""
      : text;
  };
  const label = displayText(row.label);
  const title = displayText(row.title);
  const classicMarker = /^Legacy(?:\s+Classic)?$/i.test(label);
  return {
    ...row,
    label: title ? (classicMarker ? "Classic" : label) : "",
    title: title || (!classicMarker && label) || "Task",
  };
}

function BodySkeleton({ n = 3 }) {
  return (
    <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: laneTemplate(n),
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {Array.from({ length: n }).map((_, i) => (
          <Box key={i} sx={{ px: 1.25, py: 0.75, height: 56 }}>
            <Skeleton width="55%" height={20} />
            <Skeleton width="75%" height={18} />
          </Box>
        ))}
      </Box>
      {Array.from({ length: 8 }).map((_, r) => (
        <Box
          key={r}
          sx={{
            display: "grid",
            gridTemplateColumns: laneTemplate(n),
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {Array.from({ length: n }).map((__, i) => (
            <Box key={i} sx={{ p: 1.25 }}>
              <Skeleton
                width={`${60 + ((r * 7 + i * 13) % 30)}%`}
                height={16}
              />
            </Box>
          ))}
        </Box>
      ))}
    </Box>
  );
}
BodySkeleton.propTypes = { n: PropTypes.number };

function SpanContent({ phone, children }) {
  const scroller = useRef(null);
  const [overflows, setOverflows] = useState(false);
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return undefined;
    const measure = () => setOverflows(el.scrollWidth > el.clientWidth + 2);
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => observer.disconnect();
  }, [phone, children]);
  if (!phone) return children;
  return (
    <>
      {overflows ? (
        <Typography typography="s3" color="text.secondary" sx={{ px: 1.5 }}>
          Scroll sideways for more span details.
        </Typography>
      ) : null}
      <Box
        ref={scroller}
        tabIndex={overflows ? 0 : undefined}
        role={overflows ? "region" : undefined}
        aria-label={overflows ? "Scrollable span details" : undefined}
        sx={{ minWidth: 0, overflowX: "auto", overscrollBehaviorX: "contain" }}
      >
        {children}
      </Box>
    </>
  );
}
SpanContent.propTypes = { phone: PropTypes.bool, children: PropTypes.node };

function savedAnswerOf(trial) {
  const value =
    trial?.outcome === "error"
      ? trial.error
      : trial?.output ?? trial?.final_answer;
  if (value == null) return "No saved answer for this trial.";
  if (typeof value === "string") return value || "Empty answer";
  return JSON.stringify(value, null, 2);
}

/** Width of an element, live (0 until measured). */
function useWidth(ref) {
  const [w, setW] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(([e]) =>
      setW(Math.round(e.contentRect.width)),
    );
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref]);
  return w;
}
function useHeight(ref, dep) {
  const [h, setH] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(([e]) =>
      setH(Math.round(e.contentRect.height)),
    );
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref, dep]);
  return h;
}

/**
 * TaskCompareWorkspace — Side by side in ONE view (ONE-VIEW-SPEC §7): the
 * plain reading line of each step that opens in place to its exact call,
 * a collapsible Map, one toolbar with a `View ▾` menu, one lane header
 * with hover-card metrics, an Inspect panel (Answers · Checks · Timeline ·
 * Tool calls · Prompts · Workspace · Scores · JSON) and the review bar.
 *
 * Props (frozen):
 * @param {string} props.datasetId
 */
/**
 * Side by side, inside its own error boundary (IT-R3 G4 P1): a render error
 * in one task keeps the app shell and offers `Open raw trace` / `Back to
 * the list`; route, runs and row changes reset it.
 */
function useAskFalcon() {
  const navigate = useNavigate();
  const { allowed } = useFeatureAllowed("falcon_ai");
  const openSidebar = useFalconStore((st) => st.openSidebar);
  const setPendingPrompt = useFalconStore((st) => st.setPendingPrompt);
  return useCallback(
    (text) => {
      if (!allowed) {
        guardedNavigate(navigate)("/dashboard/falcon-ai");
        return;
      }
      if (text) setPendingPrompt(text);
      openSidebar();
    },
    [allowed, navigate, openSidebar, setPendingPrompt],
  );
}

export default function TaskCompareWorkspace({ datasetId }) {
  return (
    <TaskCompareBoundary datasetId={datasetId}>
      <Workspace datasetId={datasetId} />
    </TaskCompareBoundary>
  );
}

TaskCompareWorkspace.propTypes = { datasetId: PropTypes.string.isRequired };

function Workspace({ datasetId }) {
  useHideFab(true);
  const { role, user } = useAuthContext();
  const isViewer = READ_ONLY_ROLES.includes(role);
  const me = user?.name ?? user?.full_name ?? "You";
  const phone = useMediaQuery("(max-width:420px)");
  const fitLanes = useMediaQuery("(max-width:900px)");
  const wide = useMediaQuery("(min-width:1440px)");
  const roomy = useMediaQuery("(min-width:1600px)");
  const short = useViewportDensity() === "short";
  const rootRef = useRef(null);
  const runsRef = useRef(null);
  const pagerRef = useRef(null);
  const spanHeading = useRef(null);
  const rootW = useWidth(rootRef);
  const [railCollapsed, setRailCollapsed] = useState(
    () => ls.get(RAIL_KEY) === "1",
  );
  const [railPinned, setRailPinned] = useState(false);
  const railStrip = phone || (wide ? railCollapsed : !railPinned);
  const [tasksOpen, setTasksOpen] = useState(false);
  useEffect(() => {
    if (!phone) setTasksOpen(false);
  }, [phone]);
  // Default lanes = what fits (A4-15): baseline + the runs that disagree,
  // max(2, floor(lane area / 300)); a URL `runs=` always wins.
  const laneArea =
    (rootW ||
      (typeof window !== "undefined" ? window.innerWidth - 200 : 1080)) -
    (railStrip ? RAIL_COLLAPSED : RAIL_WIDTH);
  const maxLanes = maxLanesFor(laneArea);
  const st = useTaskCompareState();
  const d = useWorkspaceData({ datasetId, st, maxLanes, user: me });
  const [prefs, patchPrefs] = useLayoutPrefs("taskCompare");
  const [focusIdx, setFocusIdx] = useState(1);
  const [traceId, setTraceId] = useState(null);
  const [query, setQuery] = useState("");
  const [laneSort, setLaneSort] = useState("matrix");
  const askFalcon = useAskFalcon();
  const navigate = useNavigate();
  const { params: p, view } = st;
  const lanes = d.lanes;
  // What the boundary's `Open raw trace` opens if a child throws (written
  // during render on purpose: effects never run for a render that threw).
  const report = useBoundaryReport();
  if (report)
    report.current = {
      traceId:
        lanes.find((l) => l.trial?.trace_id)?.trial?.trace_id ??
        d.row?.source?.trace_id ??
        null,
    };
  const names = useMemo(() => laneNames(lanes), [lanes]);
  const rowChecks = d.row?.checks;
  const checkName = (k) =>
    (rowChecks ?? []).find((c) => c.key === k)?.name ?? k;
  const grid = useMemo(
    () =>
      storyGrid({
        rows: d.align?.rows ?? [],
        lanes: lanes.map((l) => ({
          id: l.id,
          story: l.story,
          checks: l.checks,
        })),
        firstWrong: d.marks.firstWrongStep,
      }),
    [d.align, lanes, d.marks],
  );

  // ---- one view state: map, view menu, Inspect panel (remembered)
  const extras = prefs.extras ?? {};
  // IT-R2 G4 P8: the map opens on demand (remembered); closed, it folds
  // into the toolbar as `Map ▸ · First wrong step: 1`.
  const mapOpen = prefs.sections?.map ?? false;
  const toggleMap = () => patchPrefs({ sections: { map: !mapOpen } });
  const tcView = {
    level: p.level,
    align: view.align,
    wrap: view.wrap,
    prompts: view.prompts,
    allTrials: view.allTrials,
    laneMetrics: extras.laneMetrics === "all" ? "all" : "basic",
  };
  const setTcView = (patch) => {
    const { laneMetrics, ...url } = patch;
    if (laneMetrics)
      patchPrefs({
        extras: { laneMetrics: laneMetrics === "all" ? "all" : undefined },
      });
    if (Object.keys(url).length) st.set(url);
  };
  const resetTcView = () => {
    const { laneMetrics, ...url } = TC_VIEW_DEFAULTS;
    st.set(url);
    patchPrefs({
      extras: { laneMetrics: undefined },
      sections: { map: undefined },
    });
  };
  const allInspectTabs = useMemo(() => inspectTabsFor(lanes), [lanes]);
  // Media-only rows show the answers in the steps area (not twice).
  const inspectTabs = useMemo(() => {
    const media = ["image", "audio", "document", "video"].includes(
      lensKindOf(lanes.map((l) => l.trial?.output ?? l.trial?.final_answer)),
    );
    const noSteps = lanes.every((l) => !(l.steps ?? []).length);
    return media && noSteps && lanes.length
      ? allInspectTabs.filter((t) => t.value !== "answers")
      : allInspectTabs;
  }, [allInspectTabs, lanes]);
  const inspectTab = inspectTabs.some((t) => t.value === view.inspect)
    ? view.inspect
    : null;
  const setInspect = (v) => {
    st.set({ inspect: v });
    if (v) patchPrefs({ extras: { inspectTab: v } });
  };
  const toggleInspect = () =>
    setInspect(
      inspectTab
        ? null
        : inspectTabs.some((t) => t.value === extras.inspectTab)
          ? extras.inspectTab
          : inspectTabs[0]?.value ?? null,
    );

  // ---- R4 depth (implementation): Steps (the one view) · Graph · Call. URL
  // `depth=graph|call` beats the user's last choice (layout store, per row
  // kind), which beats the first-visit default (Call on call rows).
  const isCallRow =
    lensKindOf(lanes.map((l) => l.trial?.output ?? l.trial?.final_answer)) ===
    "call";
  // IT-R1 G4: a row whose runs return media (image / audio / document) and
  // recorded no steps opens on the answers, rendered, instead of an empty
  // Steps area.
  const mediaKind = lensKindOf(
    lanes.map((l) => l.trial?.output ?? l.trial?.final_answer),
  );
  const mediaOnly =
    ["image", "audio", "document", "video"].includes(mediaKind) &&
    lanes.length > 0 &&
    lanes.every((l) => !(l.steps ?? []).length);
  const laneCalls = useLaneCalls(
    isCallRow
      ? lanes.map((l) => ({ value: l.trial?.output ?? l.trial?.final_answer }))
      : [],
  );
  const depthKey = isCallRow ? "depthCall" : "depth";
  const depthOptions = isCallRow
    ? ["call", "steps", "graph"]
    : ["steps", "graph"];
  const pickDepth = (v) => (depthOptions.includes(v) ? v : null);
  // IT-R3 G4 P4: Graph is a tab the user picks (URL `depth=graph`), never
  // a remembered default, so `See why` and the rail always land on Steps.
  const storedDepth = pickDepth(extras[depthKey]);
  const depth =
    pickDepth(depthOf(st.sp.get("depth"))) ??
    (storedDepth === "graph" ? null : storedDepth) ??
    (isCallRow ? "call" : "steps");
  const prevDepth = useRef("steps");
  const setDepth = (v) => {
    if (!depthOptions.includes(v)) return;
    if (v !== depth) prevDepth.current = depth;
    st.set({
      depth: v === "steps" ? null : v,
      ...(v === "graph" ? {} : { gsel: null }),
    });
    patchPrefs({ extras: { [depthKey]: v } });
  };
  const laneGraphs = useLaneGraphs({ datasetId, lanes, names });
  const spanKeys = useMemo(
    () =>
      laneGraphs.graphs.map((graph) =>
        graph.tree ? spanIdsByStep(graph.tree) : null,
      ),
    [laneGraphs.graphs],
  );
  // The inspector follows its source, not a slot in the visible roster.
  const [spanPick, setSpanPick] = useState(null);
  const spanLane =
    spanPick?.rowId === d.rowId
      ? lanes.findIndex(
          (lane) =>
            lane.id === spanPick?.laneId &&
            lane.trial?.trace_id === spanPick.traceId &&
            lane.trial?.trial === spanPick.trial,
        )
      : -1;
  const currentSpanKey = spanPick ? spanKeys[spanLane]?.[spanPick.n] : null;
  const spanKey =
    !phone || currentSpanKey === spanPick?.key ? currentSpanKey : null;
  const spanPanel = (() => {
    if (!spanKey || depth !== "steps") return null;
    const graph = laneGraphs.graphs[spanLane];
    const inspected = inspectionOf(graph.tree, spanKey);
    return inspected ? { ...inspected, color: graph.color } : null;
  })();
  const focusInRuns = useCallback((element) => {
    const runs = runsRef.current;
    if (!element || !runs?.contains(element)) return;
    const { top, bottom } = element.getBoundingClientRect();
    const viewport = runs.getBoundingClientRect();
    if (top < viewport.top || bottom > viewport.bottom)
      runs.scrollTop += top - viewport.top;
    element.focus({ preventScroll: true });
  }, []);
  const closeSpan = useCallback(() => {
    setSpanPick(null);
    if (!phone) return;
    const opener = spanPick?.opener;
    requestAnimationFrame(() => {
      const runs = runsRef.current;
      if (!runs) return;
      if (
        opener?.isConnected &&
        opener.getClientRects().length &&
        !opener.closest("[inert]")
      ) {
        const bounds = opener.getBoundingClientRect();
        const grid = opener
          .closest("[data-lanes-scroller]")
          ?.getBoundingClientRect();
        const outer = runs.getBoundingClientRect();
        if (
          grid &&
          bounds.top >= Math.max(grid.top, outer.top) &&
          bounds.bottom <= Math.min(grid.bottom, outer.bottom)
        ) {
          opener.focus({ preventScroll: true });
          return;
        }
      }
      focusInRuns(pagerRef.current ?? runs);
    });
  }, [focusInRuns, phone, spanPick]);
  useEffect(() => {
    if (spanPick && (spanLane < 0 || (phone && !spanKey))) closeSpan();
  }, [closeSpan, phone, spanKey, spanLane, spanPick]);
  useLayoutEffect(() => {
    if (phone && spanKey && depth === "steps") focusInRuns(spanHeading.current);
  }, [depth, focusInRuns, phone, spanKey, spanPick]);
  const openSpan = (i, n, opener) => {
    const lane = lanes[i];
    if (!lane) return;
    setSpanPick({
      rowId: d.rowId,
      laneId: lane.id,
      traceId: lane.trial?.trace_id,
      trial: lane.trial?.trial,
      n,
      opener,
      key: spanKeys[i]?.[n],
    });
  };
  const gsel = st.sp.get("gsel");
  const gdiffOff = st.sp.get("gdiff") === "0";
  const depthSwitch = (
    <ViewSwitch
      value={depth}
      onChange={setDepth}
      options={depthOptions}
      recommended={laneGraphs.recommended}
      ariaLabel="Side by side view"
    />
  );

  // ---- steps: one line each, opened in place (outline per task + lanes)
  const fw = d.marks.firstWrongStep;
  const stepLanes = useMemo(
    () =>
      lanes.map((l) => ({
        id: l.id,
        steps: l.steps,
        story: l.story,
        checks: l.checks,
        // IT-R5 G4 P4: the trial's own result (its last step shows it).
        outcome: l.trial?.outcome ?? null,
      })),
    [lanes],
  );
  const built = useMemo(() => {
    if (!d.align && view.align !== "none") return null;
    const rows =
      view.align === "none"
        ? [
            {
              id: "all",
              kind: "list",
              cells: lanes.map((l) =>
                l.noTrace ? null : { type: "list", steps: l.steps },
              ),
            },
          ]
        : d.align.rows;
    return stepRows({ rows, lanes: stepLanes, level: p.level, firstWrong: fw });
  }, [d.align, view.align, lanes, stepLanes, p.level, fw]);
  // The rows the steps table shows (Differences only, Find in steps): the
  // table renders these and the `N of M steps match` count reads them.
  const shownRows = useMemo(
    () => shownStepRows(built, { diffOnly: Boolean(p.diff), query }),
    [built, p.diff, query],
  );
  const matchText =
    view.align !== "none" && shownRows.length
      ? stepsMatchText({ rows: shownRows.map((b) => b.row) })
      : null;
  // IT-R4 G4 P4: the other run's first action that the baseline never took
  // (its first "Only in …" group with a tool / retrieval) opens by default.
  const candGapId = useMemo(() => {
    if (!d.align || lanes.length < 2) return null;
    const won = (l) =>
      l.verdict?.scored ? l.verdict.pass === l.verdict.scored : null;
    let ci = lanes.findIndex((l, i) => i > 0 && won(l) !== won(lanes[0]));
    if (ci < 0) ci = 1;
    const ACTION = new Set(["tool", "retrieval", "command", "file_edit"]);
    const row = d.align.rows.find(
      (r) =>
        r.cells[ci]?.type === "gap" &&
        (r.cells[ci].steps ?? []).some((x) => ACTION.has(x.kind)),
    );
    return row ? gapId(row.id, lanes[ci].id) : null;
  }, [d.align, lanes]);
  const outline = useOutline({
    surface: "taskCompare",
    scopeId: `${d.rowId ?? "none"}:${d.laneIds.join(",")}`,
    ids: built?.ids ?? [],
    defaultOpen: (id) =>
      (p.level === "all" && id.startsWith("gap|")) || id === candGapId,
  });
  const openIds = useCallback(
    (ids) => ids.forEach((id) => outline.open(id)),
    [outline],
  );
  const scrollToRow = (rowId) =>
    setTimeout(() => {
      const row = document.getElementById(`tc-row-${rowId}`);
      if (!phone) row?.scrollIntoView({ block: "center", behavior: "smooth" });
      else if (runsRef.current?.contains(row))
        scrollStepWithin(row.closest("[data-lanes-scroller]"), row);
    }, 60);
  // Open a row in every lane (Shift+click, the map, N / P), or one step.
  const openRow = (rowId, focus) => {
    const row = d.align?.rows.find((r) => r.id === rowId);
    if (!row) return;
    const ids = [];
    lanes.forEach((lane, l) => {
      const cell = row.cells[l];
      if (!cell) return;
      if (cell.type === "gap") ids.push(gapId(row.id, lane.id));
      if (focus) {
        if (focus.laneId === lane.id)
          ids.push(lineId(row.id, lane.id, focus.n));
      } else if (cell.type === "step")
        ids.push(lineId(row.id, lane.id, cell.step.n));
    });
    openIds(ids);
    scrollToRow(row.id);
  };
  const onAcross = (row, l, n) => {
    const ids = [lineId(row.id, lanes[l].id, n)];
    lanes.forEach((lane, o) => {
      const cell = row.cells[o];
      if (cell?.type === "step") ids.push(lineId(row.id, lane.id, cell.step.n));
    });
    openIds(ids);
  };
  const selectStep = (laneId, n) => {
    const li = lanes.findIndex((l) => l.id === laneId);
    const row = (d.align?.rows ?? []).find((r) =>
      cellSteps(r.cells[li]).some((s) => s.n === n),
    );
    if (!row) return;
    st.set({ step: row.id.startsWith("m") ? row.id : null });
    openRow(row.id, { laneId, n });
  };
  const jumpFirstWrong = () => {
    if (fw?.rowId) {
      st.set({ step: fw.rowId.startsWith("m") ? fw.rowId : null });
      openRow(fw.rowId, { laneId: fw.laneId, n: fw.stepN });
    } else if (d.diffRows[0]) {
      st.set({ step: d.diffRows[0] });
      openRow(d.diffRows[0]);
    }
  };
  // An old `depth=steps` link: every step open once the steps are known.
  useEffect(() => {
    if (st.legacyExpandAll && built?.ids.length) {
      outline.expandAll();
      st.clearLegacyExpandAll();
    }
  }, [st.legacyExpandAll, built]); // eslint-disable-line react-hooks/exhaustive-deps

  // From a card (fr-5): once the promoted lanes are aligned, open the
  // first wrong step (highlighted, scrolled into view).
  const jumpOnLoad = useRef(false);
  const jumpRef = useRef(null);
  jumpRef.current = jumpFirstWrong;
  useEffect(() => {
    if (
      !jumpOnLoad.current ||
      d.cards ||
      d.tcQ.isFetching ||
      !built?.ids.length ||
      !fw?.rowId
    )
      return undefined;
    if (!d.laneIds.includes(fw.laneId)) return undefined;
    jumpOnLoad.current = false;
    // after the outline re-scopes to the new lanes
    const t = setTimeout(() => jumpRef.current?.(), 250);
    return () => clearTimeout(t);
  }, [d.cards, built, fw, d.tcQ.isFetching]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (phone && depth === "steps" && !mediaOnly) return;
    if (focusIdx > lanes.length - 1) setFocusIdx(Math.max(0, lanes.length - 1));
    if (focusIdx === 0 && lanes.length > 1 && !d.blind) setFocusIdx(1);
  }, [depth, lanes.length, mediaOnly, phone]); // eslint-disable-line react-hooks/exhaustive-deps

  // Classic lanes point to saved experiment cells, not analysis run records.
  const legacyCompare = Boolean(d.classicKind);
  const taskForDisplay = legacyCompare
    ? classicTaskDisplay(d.row, d.rowId)
    : d.row;
  const openTrace = (laneId) => {
    const lane = lanes.find((l) => l.id === laneId);
    if (lane?.trial?.trace_id) setTraceId(lane.trial.trace_id);
    else notify("No trace for this trial", { key: "tc-trace" });
  };
  const a = useWorkspaceActions({
    datasetId,
    st,
    d,
    focusIdx,
    setFocusIdx,
    ui: {
      me,
      openTrace,
      dialogOpen: Boolean(traceId || (phone && tasksOpen)),
      nameOf: (l) => names.get(l?.id),
      rowLabel: taskForDisplay?.label || taskForDisplay?.title,
      openRow,
      expandAll: outline.expandAll,
      collapseAll: outline.collapseAll,
      toggleMap,
      mapOpen,
      toggleInspect,
      inspectOpen: Boolean(inspectTab),
      closeInspect: () => setInspect(null),
      // Explicitly opened steps only (Level Everything opens gaps itself).
      anyOpen: (built?.ids ?? []).some(
        (id) => !id.startsWith("gap|") && outline.isOpen(id),
      ),
      jumpFirstWrong,
      extraHandlers: {
        ...(phone && depth === "steps" && !mediaOnly
          ? { prevCandidate: undefined, nextCandidate: undefined }
          : {}),
        graphView: () =>
          setDepth(depth === "graph" ? prevDepth.current ?? "steps" : "graph"),
        ...(depth === "graph" ? { inspect: undefined } : {}),
        // `Q` (blink) belongs to the image lens; listed greyed until one is
        // mounted (the lens binds its own handler while focused).
        blink: {
          run: () => {},
          when: () => false,
          reason: "Needs an image lens",
        },
        ...(depth === "graph" && gsel
          ? {
              escape: () => {
                const el = document.activeElement;
                const overlay = document.querySelector(
                  ".MuiPopover-root, .MuiMenu-root, .MuiDialog-root, .MuiDrawer-root",
                );
                if (
                  overlay ||
                  (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA"))
                )
                  return;
                st.set({ gsel: null });
              },
            }
          : {}),
      },
    },
  });

  const dockTab = view.dock ?? "closed";
  const setDock = (v) => st.set({ dock: v === "closed" ? null : v });

  const setLanes = (ids) =>
    st.set({
      runIds: ids,
      baselineId: ids.includes(d.baselineId)
        ? d.baselineId
        : ids.find((x) => !x.startsWith("session:")) ?? null,
    });
  const productionId = d.row?.source?.ref
    ? `session:${d.row.source.ref}`
    : null;

  // `Test a fix` (R4 implementation, fr-6/fr-7): opens X's dock on the run's
  // experiment (`from: failed_lane`; `node` = the step to fix, when known).
  // IT-R2 G4 (S1): scoped to the rows that fail for the same cause (R5
  // root causes), with the pair (`cand`, `baseline`) and the way back.
  const hiddenBaseline = d.classicKind === "mixed" && isLegacyId(p.baselineId);
  const firstIsBaseline =
    !hiddenBaseline && !d.blind && lanes[0]?.kind !== "production";
  const causeRuns = lanes.filter(
    (l) => l.kind !== "production" && !isOffMatrixId(l.id),
  );
  const rootCausesEnabled = !legacyCompare && causeRuns.length > 1 && !isViewer;
  const { data: rootCauses, error: rootCausesError } = useRootCauses(
    {
      datasetId,
      runIds: causeRuns.map((l) => l.id),
      baselineId: d.baselineId ?? causeRuns[0]?.id ?? null,
    },
    { enabled: rootCausesEnabled, errorHandled: isIncompleteAnalysisEvidence },
  );
  const location = useLocation();
  const testFix = (lane, node) =>
    navigate(
      fixStepHref({
        lane,
        node,
        rowId: d.rowId,
        causes: rootCauses?.causes,
        // The pair: the baseline, or (fixing the baseline itself) the run
        // it is compared with.
        baselineId:
          [d.baselineId, ...causeRuns.map((l) => l.id)].find(
            (x) => x && x !== lane.id,
          ) ?? null,
        back: `${location.pathname}${location.search}`,
        iterateHref,
      }),
    );
  // dataset integration FE-0: `Fix this step` only for a lane Test a fix applies to (a
  // prompt or agent run); a code, harness or voice lane gets none.
  const canTestFix = (lane) =>
    !isViewer &&
    lane.kind !== "production" &&
    Boolean(lane.experiment_id) &&
    canIterate({ kind: lane.kind });

  const laneActions = (lane, i) => [
    {
      label: "Make baseline",
      keyCap: "B",
      icon: "solar:tag-linear",
      onClick: () => a.makeBaseline(i),
      disabled: i === 0 || lane.kind === "production" || d.blind,
      reason:
        i === 0
          ? hiddenBaseline
            ? "The requested baseline isn't shown in these lanes"
            : "Already the baseline"
          : d.blind
            ? "Turn Blind off to change the baseline"
            : "A production trace can't be the baseline",
    },
    {
      label: "Expand all steps in this lane",
      icon: "solar:chevrons-up-down-linear",
      onClick: () =>
        openIds(
          (built?.ids ?? []).filter(
            (id) => id.includes(`|${lane.id}|`) || id.endsWith(`|${lane.id}`),
          ),
        ),
      disabled: lane.noTrace,
      reason: "No steps for this trial",
    },
    {
      label: "Open full trace ↗",
      icon: "solar:square-top-down-linear",
      onClick: () => openTrace(lane.id),
      disabled: !lane.trial?.trace_id,
      reason: "No trace for this trial",
    },
    {
      label: "Copy run id",
      icon: "solar:copy-linear",
      onClick: async () =>
        notify(
          (await copyText(lane.id))
            ? `Copied ${lane.label} run id`
            : "Couldn't copy",
          { key: "tc-copy" },
        ),
      disabled: lane.kind === "production" || d.blind,
      reason: d.blind
        ? "Hidden in blind review"
        : "Production lanes have no run id",
    },
    {
      label: view.allTrials ? "Hide every trial" : "Show every trial",
      icon: "solar:diagram-up-linear",
      onClick: () => st.set({ allTrials: !view.allTrials }),
      disabled: (lane.trials?.length ?? 0) < 2,
      reason: "This run has one trial here",
    },
    // L7b G3: only on a lane Test a fix applies to (a prompt or agent run);
    // a code, harness or voice lane has no such item.
    ...(canTestFix(lane)
      ? [
          {
            label: "Test a fix",
            icon: "solar:settings-linear",
            onClick: () => testFix(lane),
            tooltip: `Iterate ${names.get(lane.id) ?? lane.label} on ${taskForDisplay?.label || "this task"}`,
          },
        ]
      : []),
    // Offered with the Add-data sheet it opens, never without it.
    ...(isSurfaceShown("dataset.fromProduction")
      ? [
          {
            label: "Add output to dataset as expected…",
            icon: "solar:database-linear",
            onClick: () =>
              openAddData({
                source: {
                  kind: "experiment",
                  dataset_id: datasetId,
                  run_id: lane.id,
                  row_ids: [d.rowId],
                },
                target: null,
                shape: "rows",
              }),
            disabled: lane.kind === "production" || isViewer,
            reason: isViewer
              ? "You have view access. Ask an editor to add data."
              : "Use Observe to add production traces",
          },
        ]
      : []),
    ...(legacyCompare
      ? []
      : [
          { divider: true },
          {
            label: "Hide lane",
            icon: "solar:eye-closed-linear",
            danger: true,
            onClick: () => {
              const prev = p.runIds;
              setLanes(d.laneIds.filter((x) => x !== lane.id));
              notify(`Hid ${lane.blindName ?? lane.label}`, {
                key: "tc-remove",
                undo: { onUndo: () => st.set({ runIds: prev }) },
              });
            },
          },
        ]),
  ];

  const onDelta = (lane) => (key) => {
    if (key === "steps") st.set({ diff: true });
    else if (key === "toolErrors") {
      const err = (lane.steps ?? []).find((s) => s.error);
      if (err) selectStep(lane.id, err.n);
    } else setInspect("timeline");
  };

  const header = (gutters, active = null, layout) =>
    lanes.map((l, i) => (
      <Fragment key={l.id}>
        {gutters && i > 0 ? <Box /> : null}
        <Box
          data-lane-track
          {...phoneLaneProps(i, active)}
          sx={{
            minWidth: 0,
            outline: focusIdx === i ? "2px solid" : "none",
            outlineColor: l.color?.solid,
            outlineOffset: -2,
            borderLeft: i && !gutters ? "1px solid" : 0,
            borderColor: "divider",
          }}
        >
          <LaneHeader
            layout={layout}
            lane={l}
            trial={l.trial}
            baseTrial={hiddenBaseline ? undefined : lanes[0]?.trial}
            isBaseline={i === 0 && !d.blind && !hiddenBaseline}
            focused={focusIdx === i}
            onFocus={() => setFocusIdx(i)}
            onTrial={(n) => st.set({ trials: { ...p.trials, [l.id]: n } })}
            onStepTrial={(dir) => a.setTrial(i, dir)}
            fmt={p.fmt}
            onFmt={(v) => st.set({ fmt: v })}
            onDelta={onDelta(l)}
            blind={d.blind}
            actions={laneActions(l, i)}
            allTrials={view.allTrials}
            metricsAll={tcView.laneMetrics === "all"}
            displayName={names.get(l.id)}
            run={laneGraphs.runOf?.(l.id) ?? undefined}
            onTestFix={canTestFix(l) && !d.blind ? () => testFix(l) : undefined}
          />
        </Box>
      </Fragment>
    ));

  const loadingBody =
    d.runsQ.isLoading ||
    (d.selection.length && d.matrixQ.isLoading) ||
    (d.tcQ.isLoading && !d.data) ||
    (legacyCompare && d.tcQ.isPlaceholderData);
  const legacyUnavailable =
    legacyCompare &&
    !loadingBody &&
    (d.tcQ.error?.statusCode === 404 ||
      (!d.tcQ.isError && (!lanes.length || !d.rowId)));
  const classicNotice =
    d.classicKind === "mixed"
      ? "mixed"
      : d.classicKind === "all"
        ? (d.tcQ.isLoading && !d.data) ||
          d.tcQ.isPlaceholderData ||
          (d.tcQ.isError && d.tcQ.error?.statusCode !== 404)
          ? "pending"
          : !lanes.length || !d.rowId
            ? "missing"
            : d.legacyRowUnavailable
              ? "partial"
              : "saved"
        : null;
  const legacyAnswersOnly =
    lanes.length > 0 && lanes.every((l) => isLegacyId(l.id));
  const untraced = lanes.filter(
    (l) => l.noTrace && l.kind !== "production" && !isLegacyId(l.id),
  );
  const untracedNote =
    untraced.length && !mediaOnly
      ? `${untraced.map((l) => names.get(l.id) ?? l.label).join(" and ")} ${untraced.length === 1 ? "has" : "have"} nothing to compare here: ${untraced[0].noTraceReason}. Pick another trial with [ or ].`
      : null;
  const scores = lanes.map((lane) => trialScore(lane.trial));
  const scoreDifference = scoresDiffer(scores);
  const comparisonIncomplete = lanes.some((lane) => lane.noTrace);
  const summary = resultSummary({
    lanes,
    names,
    baselineId: firstIsBaseline ? lanes[0]?.id : null,
  });
  // Call rows: what changed between the two calls' configs (IT-R1 G4).
  const callChange =
    isCallRow && lanes.length >= 2 && !d.blind
      ? voiceChangeLine(
          laneGraphs.runOf?.(lanes[0].id)?.config,
          laneGraphs.runOf?.(lanes[1].id)?.config,
        )
      : null;
  // Call rows: the Why comes from the calls' own metrics (IT-R1 G4).
  const callWhy = isCallRow
    ? voiceWhy({ lanes, calls: laneCalls.calls, names, fmtMs })
    : null;
  const whyText =
    callWhy ??
    // IT-R5 G4 P2: a media row says which check failed and where it passes.
    (mediaOnly ? scoreWhy({ lanes, names }) : null) ??
    whyLine({
      grid,
      rows: d.align?.rows ?? [],
      lanes,
      names,
      checkName,
    }) ??
    untracedNote;
  const fwb = grid.firstWrongBeat;
  const fwNote = fwb
    ? firstWrongNote({
        beat: fwb.beat,
        row: d.align?.rows.find((r) => r.id === fwb.rowId),
        laneIdx: fwb.lane,
        checkName: fw?.checkKey ? checkName(fw.checkKey) : null,
      })
    : null;
  const notes = d.review?.notes ?? [];
  const anchorStep = (() => {
    const row = d.align?.rows.find((r) => r.id === d.anchorRowId);
    const cell = row?.cells[focusIdx] ?? row?.cells[0];
    const lane = lanes[row?.cells[focusIdx] ? focusIdx : 0];
    return cell?.step
      ? {
          laneId: lane.id,
          label: lane.blindName ?? lane.label,
          stepN: cell.step.n,
        }
      : null;
  })();

  // Steps area height: the Inspect panel opens at 40 % of it (remembered).
  const areaRef = useRef(null);
  const showSteps =
    !d.cards && d.laneIds.length >= 2 && !d.tcQ.isError && !loadingBody;
  const areaH = useHeight(areaRef, showSteps);
  // IT-R2 G4 P6: on a call row the call keeps its audio + 3 turns
  // (CALL_LENS_MIN): Inspect gets the rest, and floats as a sheet when
  // that is less than its minimum.
  const callCap =
    depth === "call" ? Math.max(0, (areaH || 0) - 60 - CALL_LENS_MIN) : null;
  const inspectH = Math.max(
    INSPECT_MIN_H,
    Math.min(
      Math.max(INSPECT_MIN_H, areaH - 80),
      callCap ?? Infinity,
      Number(extras.inspectH) || Math.round((areaH || 400) * 0.4),
    ),
  );
  const inspectSheet =
    !phone &&
    ((short && depth !== "call") ||
      (depth === "call" && callCap != null && callCap < INSPECT_MIN_H));

  let body;
  if (legacyUnavailable) {
    body =
      d.classicKind === "all" ? (
        <DesignEmptyState
          title="No lanes for these Classic experiments"
          description="Go back to Experiments to choose another comparison."
        />
      ) : null;
  } else if (!legacyCompare && d.cards && d.pairPending) {
    body = <BodySkeleton n={2} />;
  } else if (!legacyCompare && d.cards) {
    body = d.tcQ.isError ? (
      <ErrorState
        thing="these runs"
        error={d.tcQ.error}
        onRetry={() => d.tcQ.refetch()}
      />
    ) : loadingBody ? (
      <BodySkeleton n={4} />
    ) : (
      <CardsView
        lanes={lanes}
        defaultIds={d.defaultIds}
        onPromote={(ids) => {
          jumpOnLoad.current = true;
          setLanes(ids);
        }}
        onOpenSteps={(id) => {
          const base = d.baselineId ?? d.defaultIds[0];
          const ids =
            id === base
              ? d.defaultIds
              : [base, id].filter((x, i, a) => x && a.indexOf(x) === i);
          jumpOnLoad.current = true;
          setFocusIdx(1);
          setLanes(ids);
        }}
      />
    );
  } else if (!legacyCompare && d.laneIds.length < 2) {
    body = (
      <EmptyState
        icon="solar:transfer-horizontal-linear"
        title="Pick at least 2 runs to compare side by side."
        body="Side by side shows what each run did on the same task, step by step."
        actions={[
          ...(d.defaultIds.length > 1 && d.laneIds.length === 1
            ? [
                {
                  label: `Add ${d.runById.get(d.defaultIds[1])?.label ?? "the most different run"} (most different here)`,
                  onClick: () =>
                    setLanes([
                      d.laneIds[0],
                      d.defaultIds.find((x) => x !== d.laneIds[0]),
                    ]),
                },
              ]
            : []),
          { label: "Back", onClick: a.goBack },
        ]}
        sx={{ mt: 6 }}
      />
    );
  } else if (d.tcQ.isError) {
    body = (
      <ErrorState
        thing="this task"
        error={d.tcQ.error}
        onRetry={() => d.tcQ.refetch()}
        sx={{ mt: 6 }}
      />
    );
  } else if (loadingBody) {
    body = <BodySkeleton n={d.laneIds.length} />;
  } else {
    const diffNav = {
      total: d.diffRows.length,
      index: d.diffRows.indexOf(d.anchorRowId) + 1,
      next: () => a.stepDiff(1),
      prev: () => a.stepDiff(-1),
    };
    const stepLaneList = lanes.map((l) => ({
      ...l,
      label: names.get(l.id) ?? l.blindName ?? l.label,
    }));
    // Map closed: its two markers fold into the toolbar (one click jumps).
    const foldedMark =
      !mapOpen && d.align
        ? fw?.rowId
          ? {
              text: `First wrong step: ${fw.stepN ?? ""}`.trim(),
              tip: d.firstWrongText,
              wrong: true,
              go: jumpFirstWrong,
            }
          : d.marks.firstDifference?.rowId
            ? {
                text: `First difference: step ${d.marks.firstDifference.baseStepN}`,
                tip: d.firstDiffText,
                wrong: false,
                go: () => {
                  const id = d.marks.firstDifference.rowId;
                  st.set({ step: id.startsWith("m") ? id : null });
                  openRow(id);
                },
              }
            : null
        : null;
    const toolbarMarker = foldedMark ? (
      <CustomTooltip
        describeChild
        show
        size="small"
        title={`${foldedMark.tip || foldedMark.text} · click to open it`}
      >
        <Button
          size="small"
          color="inherit"
          onClick={foldedMark.go}
          data-testid="tc-folded-mark"
          startIcon={
            <Iconify
              icon={foldedMark.wrong ? "solar:danger-triangle-linear" : "solar:routing-2-linear"}
              width={11}
            />
          }
          sx={{
            typography: "s2",
            minWidth: 0,
            flexShrink: 1,
            ...(phone
              ? {
                  minHeight: 44,
                  justifyContent: "flex-start",
                  textAlign: "left",
                  whiteSpace: "normal",
                  overflowWrap: "anywhere",
                }
              : { overflow: "hidden", whiteSpace: "nowrap" }),
            color: foldedMark.wrong ? "error.main" : "primary.main",
          }}
        >
          {foldedMark.text}
        </Button>
      </CustomTooltip>
    ) : null;
    // Map lives in the View menu (M still toggles it).
    const toolbarEnd = (
      <TcViewMenu
        alignHelp={`${d.mixedKinds ? `Comparing different kinds of run (${d.mixedKinds}): steps are aligned on actions, not on wording. ` : ""}${howAlignedHelp()} ${stepNumbersHelp(names.get(lanes[0]?.id) ?? "the baseline")}`}
        mapModified={prefs.sections?.map !== undefined}
        view={tcView}
        mapOpen={mapOpen}
        onChange={setTcView}
        onMap={(on) => on !== mapOpen && toggleMap()}
        onReset={resetTcView}
        blind={Boolean(p.blind)}
        onBlind={d.cards ? undefined : () => st.set({ blind: !p.blind })}
        diffOnly={Boolean(p.diff)}
        onDiffOnly={(v) => st.set({ diff: v })}
        outline={outline}
      />
    );
    const inspectBody = inspectTab ? (
      <InspectBody
        tab={inspectTab}
        graphs={laneGraphs.graphs}
        onVote={(v) =>
          a.choose(
            { a: "left", left: "left", tie: "tie", b: "right", right: "right" }[
              v
            ] ?? v,
          )
        }
        lanes={lanes}
        runOf={laneGraphs.runOf}
        input={
          d.row?.input_image ? { photo: d.row.input_image } : d.row?.input_text
        }
        wf={view.wf}
        onWf={(v) => st.set({ wf: v })}
        rowChecks={rowChecks ?? []}
        onOpenTrace={openTrace}
        onSelectStep={selectStep}
        onClose={() => setInspect(null)}
      />
    ) : null;
    const sheet = inspectTab ? (
      <InspectSheet
        height={inspectH}
        maxHeight={Math.max(INSPECT_MIN_H, areaH - 80)}
        onHeight={(h) => patchPrefs({ extras: { inspectH: h } })}
        sheet={inspectSheet}
        label={inspectTabs.find((t) => t.value === inspectTab)?.label}
      >
        {inspectBody}
      </InspectSheet>
    ) : null;
    body = (
      <>
        {/* IT-R5 G4 P5: the Call lens answers first itself (its one
            `First difference` line), so the summary banner that repeats
            it is not shown at the call depth. */}
        {depth === "call" ? null : (
          <SummaryCard
            phone={phone}
            summary={summary}
            sentence={summarySentence({
              lanes,
              names,
              why: whyText,
            })}
            // IT-R3 G4 P5: two lines, so the result and its why are never
            // cut mid-sentence on a laptop (a click shows it all).
            lines={2}
            why={whyText}
            trials={(() => {
              const caption = trialCaption({ lanes, names, picked: p.trials });
              if (!caption) return null;
              const ts = lanes.slice(0, 3).map((l) => l.trial?.trial ?? 1);
              const n = Math.max(...lanes.map((l) => l.trials?.length ?? 1));
              return { caption, short: `Trials ${ts.join(" · ")} of ${n}` };
            })()}
            differently={
              isCallRow || d.blind
                ? null
                : differentlyLine({
                    grid,
                    rows: d.align?.rows ?? [],
                    lanes,
                    names,
                  })
            }
            lanes={lanes}
            names={names}
            baselineId={firstIsBaseline ? lanes[0]?.id : null}
            // IT-R4 G4 P5: the toolbar's `First wrong step` jumps there and
            // the top bar's Ask Falcon rewrites; no second button for either.
            onJump={
              (fw || d.diffRows.length) && !foldedMark ? jumpFirstWrong : null
            }
            onRewrite={null}
          />
        )}
        {mapOpen && d.align ? (
          <MapStrip
            rows={d.align.rows}
            lanes={lanes}
            names={names}
            firstWrong={fw}
            firstDifference={d.marks.firstDifference}
            width={view.width}
            onWidth={(v) => st.set({ width: v })}
            onHide={toggleMap}
            onSelect={(r) => {
              st.set({ step: r.id.startsWith("m") ? r.id : null });
              openRow(r.id);
            }}
            onFirstWrong={jumpFirstWrong}
            firstWrongText={d.firstWrongText}
            firstDiffText={d.firstDiffText}
            onFirstDifference={() => {
              const id = d.marks.firstDifference?.rowId;
              if (!id) return;
              st.set({ step: id.startsWith("m") ? id : null });
              openRow(id);
            }}
            anchor={d.anchorRowId}
          />
        ) : null}
        {/* Steps and saved answers have a LaneHeader; standalone views
            still need to show each run's verdict. */}
        {lanes.length > 0 && (depth !== "steps" || mediaOnly) ? (
          <Stack
            direction="row"
            flexWrap="wrap"
            columnGap={2}
            rowGap={0.5}
            sx={{
              px: 1.5,
              py: 0.5,
              flexShrink: 0,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {lanes.map((lane) => {
              const name = names.get(lane.id) ?? lane.label;
              return (
                <Stack
                  key={lane.id}
                  data-call-verdict={depth === "call" ? lane.id : undefined}
                  direction="row"
                  alignItems="center"
                  gap={0.75}
                  sx={{
                    minWidth: 0,
                    maxWidth: "100%",
                    ...(phone &&
                      depth === "call" && {
                        flexBasis: "100%",
                        flexWrap: "wrap",
                        "& > .MuiStack-root": {
                          maxWidth: "100%",
                          minWidth: 0,
                          height: "auto",
                          minHeight: 22,
                          "& .MuiTypography-root": {
                            minWidth: 0,
                            whiteSpace: "normal",
                            overflowWrap: "anywhere",
                          },
                        },
                      }),
                  }}
                >
                  <Typography
                    typography="s2"
                    noWrap={!(phone && depth === "call")}
                    title={name}
                    sx={
                      phone && depth === "call"
                        ? { minWidth: 0, overflowWrap: "anywhere" }
                        : undefined
                    }
                  >
                    {name}
                  </Typography>
                  <VerdictChip verdict={lane.verdict} />
                </Stack>
              );
            })}
          </Stack>
        ) : null}
        <Box
          ref={areaRef}
          sx={{
            position: "relative",
            flex: phone ? "0 0 auto" : 1,
            minHeight:
              phone && (depth === "graph" || mediaOnly || legacyAnswersOnly)
                ? "clamp(280px, 55dvh, 480px)"
                : 0,
            minWidth: 0,
            display: "flex",
            flexDirection: "column",
          }}
        >
          {depth === "graph" && isCallRow ? (
            // IT-R2 G4 P5 (rule 15): a call declares no agent graph, so its
            // Graph tab draws the calls' turns on one time axis.
            <Stack sx={{ flex: 1, minHeight: 0 }}>
              <Stack
                direction="row"
                alignItems="center"
                gap={1.5}
                sx={{
                  px: 1.5,
                  height: 36,
                  flexShrink: 0,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  minWidth: 0,
                }}
              >
                {depthSwitch}
                <Typography typography="s2" color="text.secondary" noWrap>
                  Turn timeline · the calls declare no agent graph
                </Typography>
              </Stack>
              <CallTurnTimeline
                lanes={lanes.map((l) => ({
                  runId: l.id,
                  label: names.get(l.id) ?? l.label,
                  color: l.color?.solid,
                }))}
                calls={laneCalls.calls}
                onFocusTurn={(t) => {
                  st.set({ turn: t || null });
                  setDepth("call");
                }}
              />
            </Stack>
          ) : depth === "graph" ? (
            <TcGraphView
              graphs={laneGraphs.graphs}
              gsel={gsel}
              onGsel={(v) => st.set({ gsel: v })}
              overlay={!gdiffOff}
              onOverlay={(on) => st.set({ gdiff: on ? null : "0" })}
              depthSwitch={depthSwitch}
              keysEnabled={!traceId && !(phone && tasksOpen)}
              onOpenStep={({ laneId, name, spanIds }) => {
                // IT-R5 G4 P1: a node click opens its step in Steps.
                const l = lanes.findIndex((x) => x.id === laneId);
                const g = laneGraphs.graphs[l];
                if (l < 0 || !g?.tree) return;
                const bySpan = Object.entries(spanIdsByStep(g.tree));
                const hit =
                  bySpan.find(([, id]) => (spanIds ?? []).includes(id)) ?? null;
                const n = hit ? Number(hit[0]) : null;
                const row = d.align?.rows.find(
                  (r) =>
                    r.cells[l]?.type === "step" &&
                    (n != null
                      ? r.cells[l].step.n === n
                      : r.cells[l].step.name === name),
                );
                setDepth("steps");
                if (row)
                  setTimeout(
                    () =>
                      openRow(row.id, n != null ? { laneId, n } : undefined),
                    120,
                  );
              }}
            />
          ) : depth === "call" ? (
            <Stack
              sx={{ flex: phone ? "0 0 auto" : 1, minWidth: 0, minHeight: 0 }}
            >
              <Stack
                direction="row"
                alignItems="center"
                gap={1.5}
                sx={{
                  px: 1.5,
                  height: phone ? "auto" : 36,
                  ...(phone && {
                    flexWrap: "wrap",
                    py: 0.5,
                    "& .MuiToggleButtonGroup-root": {
                      flexWrap: "wrap",
                      maxWidth: "100%",
                    },
                    "& button": { minHeight: 44, minWidth: 44 },
                  }),
                  flexShrink: 0,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  minWidth: 0,
                }}
              >
                {depthSwitch}
                {callChange ? (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    noWrap={!phone}
                    title={`What changed: ${callChange}`}
                    data-testid="tc-call-changed"
                    sx={{
                      minWidth: 0,
                      ...(phone && {
                        flexBasis: "100%",
                        overflowWrap: "anywhere",
                      }),
                    }}
                  >
                    <Box
                      component="span"
                      sx={{ color: "text.primary", fontWeight: 600 }}
                    >
                      What changed:
                    </Box>{" "}
                    {callChange}
                  </Typography>
                ) : null}
              </Stack>
              <Box
                sx={
                  phone
                    ? { minWidth: 0 }
                    : { flex: 1, minHeight: 0, overflow: "auto", p: 1.5 }
                }
              >
                <ModalityLens
                  kind="call"
                  // Fills the pane: the transcript takes the room left.
                  phoneCall={phone}
                  height={
                    phone ? undefined : Math.max(320, (areaH || 600) - 36 - 24)
                  }
                  rowId={d.rowId}
                  lanes={lanes.map((l, i) => ({
                    runId: l.id,
                    label: names.get(l.id) ?? l.label,
                    color: l.color?.solid,
                    isBaseline: i === 0 && !d.blind && !hiddenBaseline,
                    // IT-R5 G4 P5: the checks this call failed (chips under
                    // the first-difference line).
                    // (a voice call has no anchored checks: its failed
                    // evals, by name).
                    failing: [
                      ...(l.trial?.checks ?? [])
                        .filter((c) => c?.passed === false)
                        .map((c) => checkName(c.key)),
                      ...Object.values(l.trial?.scores ?? {})
                        .filter((x) => x?.status === "failed" && x.name)
                        .map((x) => x.name),
                    ],
                    value: l.trial?.output ?? l.trial?.final_answer,
                    trace_id: l.trial?.trace_id ?? undefined,
                    // Task completion for every run (never a dash).
                    passed: l.verdict?.scored
                      ? l.verdict.pass === l.verdict.scored
                      : undefined,
                  }))}
                  focusTurn={
                    Number(st.sp.get("turn")) > 0
                      ? Number(st.sp.get("turn"))
                      : undefined
                  }
                  onFocusTurn={(t) => st.set({ turn: t || null })}
                  keysEnabled={!(phone && tasksOpen)}
                />
              </Box>
            </Stack>
          ) : mediaOnly ? (
            <Stack
              sx={{ flex: 1, minHeight: 0 }}
              data-testid="tc-media-answers"
            >
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{
                  px: 1.5,
                  py: 0.75,
                  flexShrink: 0,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                {`No steps — ${lanes.length > 1 ? "these runs return" : "this run returns"} ${mediaKind === "image" ? "an image" : mediaKind === "audio" ? "audio" : mediaKind === "video" ? "a video" : "a document"}. Their answers, side by side:`}
              </Typography>
              <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 1.5 }}>
                <InspectBody
                  tab="answers"
                  compact={false}
                  lensHeight={Math.max(320, (areaH || 600) - 72)}
                  lanes={lanes}
                  input={
                    d.row?.input_image
                      ? { photo: d.row.input_image }
                      : d.row?.input_text
                  }
                  onVote={(v) =>
                    a.choose(
                      {
                        a: "left",
                        left: "left",
                        tie: "tie",
                        b: "right",
                        right: "right",
                      }[v] ?? v,
                    )
                  }
                />
              </Box>
            </Stack>
          ) : legacyAnswersOnly ? (
            <LanesGrid
              laneCount={lanes.length}
              fit={fitLanes}
              header={header(false, null, phone ? "phone" : "classic")}
            >
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: laneTemplate(lanes.length),
                }}
              >
                {lanes.map((lane) => (
                  <Typography
                    key={lane.id}
                    typography="s1"
                    sx={{
                      p: 1.5,
                      minWidth: 0,
                      whiteSpace: "pre-wrap",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {savedAnswerOf(lane.trial)}
                  </Typography>
                ))}
              </Box>
            </LanesGrid>
          ) : (
            <Box
              sx={{
                flex: phone ? "0 0 auto" : 1,
                minWidth: 0,
                minHeight: 0,
                display: "flex",
                flexDirection: phone ? "column" : "row",
              }}
            >
              <Box
                sx={{
                  flex: phone ? "0 0 auto" : 1,
                  minWidth: 0,
                  minHeight: 0,
                  inlineSize: phone ? "100%" : undefined,
                  display: "flex",
                  flexDirection: "column",
                }}
              >
                <StepsView
                  // IT-R3 G4 P4: no `Graph recommended` banner; the Graph
                  // tab keeps its dot and tooltip (ViewSwitch).
                  phone={phone}
                  fit={fitLanes}
                  pagerRef={pagerRef}
                  onActiveLane={setFocusIdx}
                  onOpenSpan={openSpan}
                  canOpenSpan={(i, n) => Boolean(spanKeys[i]?.[n])}
                  canFixStep={(l) =>
                    lanes[l]?.kind === "production" ||
                    canIterate({ kind: lanes[l]?.kind })
                  }
                  onFixStep={(l) =>
                    canTestFix(lanes[l]) && !d.blind
                      ? testFix(lanes[l], laneGraphs.graphs[l]?.failedName)
                      : notify("Only runs from an experiment can test a fix", {
                          key: "tc-fix",
                        })
                  }
                  toolbarStart={depthSwitch}
                  built={built}
                  lanes={stepLaneList}
                  header={(active) =>
                    header(
                      view.align !== "none",
                      active,
                      phone ? "phone" : fitLanes ? "tablet" : undefined,
                    )
                  }
                  view={view}
                  setView={st.set}
                  diffOnly={p.diff}
                  outline={outline}
                  onAcross={onAcross}
                  anchor={d.anchorRowId}
                  firstDifferenceRowId={d.marks.firstDifference?.rowId}
                  query={query}
                  shownRows={shownRows}
                  onQuery={setQuery}
                  searchRef={a.stepSearchRef}
                  diffNav={diffNav}
                  scoreDifference={scoreDifference}
                  comparisonIncomplete={comparisonIncomplete}
                  toolbarEnd={toolbarEnd}
                  toolbarMarker={toolbarMarker}
                  fwNote={fwNote}
                  checkName={checkName}
                  promptOf={(l, n) => lanes[l]?.promptOf?.(n) ?? null}
                  onOpenTrace={(l) => openTrace(lanes[l]?.id)}
                />
              </Box>
              {spanPanel ? (
                <Box
                  data-testid="tc-span-panel"
                  component={phone ? "section" : "div"}
                  aria-label={phone ? "Span details" : undefined}
                  onKeyDown={
                    phone
                      ? (e) => {
                          if (
                            e.key !== "Escape" ||
                            e.defaultPrevented ||
                            e.target.closest?.(
                              "[role=menu], [role=dialog], [role=combobox]",
                            )
                          )
                            return;
                          e.stopPropagation();
                          if (
                            e.target.closest?.(
                              "input, textarea, [contenteditable=true]",
                            )
                          ) {
                            spanHeading.current?.focus({ preventScroll: true });
                          } else closeSpan();
                        }
                      : undefined
                  }
                  sx={{
                    ...(phone
                      ? {
                          inlineSize: "100%",
                          minWidth: 0,
                          boxSizing: "border-box",
                          flexShrink: 0,
                        }
                      : {
                          width: "40%",
                          minWidth: 340,
                          maxWidth: 560,
                          borderLeft: "1px solid",
                          overflow: "auto",
                        }),
                    borderColor: "divider",
                    borderTop: "3px solid",
                    borderTopColor: spanPanel.color ?? "divider",
                    display: "flex",
                    flexDirection: "column",
                    bgcolor: "background.paper",
                  }}
                >
                  {phone ? (
                    <Stack spacing={0.5} sx={{ px: 1.5, py: 1 }}>
                      <Typography
                        component="h2"
                        typography="m1"
                        ref={spanHeading}
                        tabIndex={-1}
                      >
                        Span details
                      </Typography>
                      <Stack direction="row" flexWrap="wrap" gap={1}>
                        <Button
                          size="small"
                          onClick={closeSpan}
                          sx={PHONE_TARGET}
                        >
                          Close span details
                        </Button>
                        <Button
                          size="small"
                          color="inherit"
                          onClick={() => focusInRuns(a.stepSearchRef.current)}
                          sx={PHONE_TARGET}
                        >
                          Back to Steps
                        </Button>
                      </Stack>
                    </Stack>
                  ) : null}
                  <SpanContent phone={phone}>
                    <SpanDetailPane
                      entry={spanPanel.entry}
                      allSpans={spanPanel.tree}
                      projectId={spanPanel.entry.observation_span.project}
                      traceStartTime={
                        spanPanel.tree?.[0]?.observation_span?.start_time
                      }
                      isRootSpan={false}
                      traceTags={[]}
                      onClose={closeSpan}
                      onSelectSpan={() => {}}
                      drawerOpen
                    />
                  </SpanContent>
                </Box>
              ) : null}
            </Box>
          )}
          {/* Short windows float the panel over the steps; on a call it
              docks (pushes the call up) while the call keeps its audio and
              3 turns, else it floats too (IT-R2 G4 P6). */}
          {inspectSheet ? sheet : null}
        </Box>
        {inspectSheet ? null : sheet}
        <InspectStrip
          tabs={inspectTabs}
          tab={inspectTab}
          onTab={setInspect}
          onOpen={toggleInspect}
          aside={
            lanes.length >= 2 && d.align && !comparisonIncomplete ? (
              <Typography
                typography="s3"
                color="text.secondary"
                sx={{
                  display: { xs: "none", lg: "flex" },
                  alignItems: "center",
                  gap: 0.75,
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                  mr: 0.5,
                }}
              >
                {lanes.length === 2 ? (
                  // IT-R4 G4 P4: the gutter marks, in one line.
                  <span data-testid="tc-gutter-legend">
                    {`+ only in ${names.get(lanes[1]?.id) ?? "B"} · ~ both, different · − only in ${names.get(lanes[0]?.id) ?? "A"} ·`}
                  </span>
                ) : null}
                {matchText}
              </Typography>
            ) : null
          }
        />
        <BottomDock
          viewed={a.viewed}
          onViewed={a.toggleViewed}
          notesCount={notes.length}
          notesOpen={dockTab === "notes"}
          onNotes={(o) => setDock(o ? "notes" : "closed")}
          notes={
            <NotesPanel
              notes={notes}
              onAdd={a.addNote}
              onDelete={a.deleteNote}
              inputRef={a.noteRef}
              anchorStep={anchorStep}
              laneLabelOf={(id) =>
                names.get(id) ??
                d.runById.get(id)?.label ??
                lanes.find((l) => l.id === id)?.label ??
                "a run"
              }
              me={me}
              busy={a.saving}
            />
          }
          verdictBar={
            lanes.length >= 2 ? (
              <VerdictBar
                left={a.left}
                right={a.right}
                current={a.current}
                onChoose={a.choose}
                onReason={a.reason}
                blind={d.blind}
                names={d.blind ? null : names}
                terse={!roomy}
                revealed={a.revealed}
                onReveal={() => {
                  a.setRevealed(true);
                  notify(
                    lanes
                      .map((l) => `${l.blindName} was ${l.name ?? l.label}`)
                      .join(" · "),
                    { key: "tc-reveal", autoHideDuration: 8000 },
                  );
                }}
                reveal={lanes
                  .map((l) => `${l.blindName} was ${l.name ?? l.label}`)
                  .join(" · ")}
              />
            ) : null
          }
        />
      </>
    );
  }

  return (
    <Box
      ref={rootRef}
      data-testid="task-compare"
      sx={{
        flex: 1,
        minHeight: 0,
        height: "100%",
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
        bgcolor: "background.default",
      }}
    >
      <TopBar
        phone={phone}
        classicNotice={classicNotice}
        row={taskForDisplay}
        rowId={d.tcQ.isFetched ? d.rowId : undefined}
        noExample={
          !d.row &&
          Boolean(
            d.rowId &&
              (d.tcQ.error?.statusCode === 404 || d.legacyRowUnavailable),
          )
        }
        onBack={a.goBack}
        backLabel={a.backLabel}
        onCopyLink={a.copyLink}
        onAskFalcon={() =>
          askFalcon(
            taskForDisplay
              ? `On ${taskForDisplay.label ? `${taskForDisplay.label} (${taskForDisplay.title})` : taskForDisplay.title}, compare ${lanes.map((l) => names.get(l.id) ?? l.label).join(", ")}: why do they differ?`
              : "",
          )
        }
        blind={d.blind}
        onBlind={() => st.set({ blind: !p.blind })}
        onOpenSource={() =>
          d.row?.source?.trace_id && setTraceId(d.row.source.trace_id)
        }
        shownRuns={lanes.filter((l) => l.kind !== "production").length}
        selectionCount={d.cards ? 0 : d.selection.length}
        onCards={() => st.set({ runIds: d.selection })}
        lanePicker={
          legacyCompare ? null : (
            <LanePicker
              phone={phone}
              runs={d.selectionRuns}
              laneIds={d.cards ? [] : d.laneIds}
              cells={d.mrow?.cells}
              onChange={(ids) =>
                setLanes(sortLaneIds(ids, laneSort, d.mrow?.cells))
              }
              sort={laneSort}
              onSort={(s) => (
                setLaneSort(s),
                setLanes(sortLaneIds(d.laneIds, s, d.mrow?.cells))
              )}
              sourceRef={d.row?.source?.ref}
              productionId={productionId}
              blindOn={Boolean(p.blind)}
              onBlind={d.cards ? undefined : () => st.set({ blind: !p.blind })}
              onCards={() => st.set({ runIds: d.selection })}
              blind={d.blind}
            />
          )
        }
      />
      {!legacyCompare &&
      rootCausesEnabled &&
      isIncompleteAnalysisEvidence(rootCausesError) ? (
        <Typography
          typography="s3"
          color="text.secondary"
          role="status"
          sx={{ px: 1.5, py: 0.75, flexShrink: 0 }}
        >
          Analysis isn&apos;t available for these runs: their recorded evidence
          is incomplete.
        </Typography>
      ) : null}
      <Box sx={{ flex: 1, minHeight: 0, display: "flex" }}>
        {legacyCompare && !d.matrix ? (
          d.classicKind === "all" &&
          wide &&
          !railStrip &&
          taskForDisplay &&
          lanes.length > 0 ? (
            <Box
              component="aside"
              aria-label="Current task"
              sx={{
                p: 1.5,
                width: RAIL_WIDTH,
                flexShrink: 0,
                bgcolor: "background.paper",
                borderRight: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography typography="s3" color="text.secondary">
                Current task
              </Typography>
              <Typography
                typography="s1"
                sx={{ mt: 0.5, overflowWrap: "anywhere" }}
              >
                {taskForDisplay.label ? `${taskForDisplay.label} · ` : null}
                {taskForDisplay.title}
              </Typography>
            </Box>
          ) : null
        ) : (
          <TaskRail
            phone={phone}
            drawerOpen={phone && tasksOpen}
            onDrawerChange={setTasksOpen}
            rows={d.matrix?.rows ?? []}
            sets={d.sets}
            rail={st.rail}
            note={railStrip ? null : d.railNote}
            onRail={(v) => st.set({ rail: v })}
            focusId={st.sp.get("focus") ?? undefined}
            baselineId={d.baselineId ?? undefined}
            currentRowId={d.rowId}
            onSelectRow={a.goRow}
            runs={d.selectionRuns}
            laneIds={d.cards ? p.runIds : d.laneIds}
            rowsState={d.rowsState}
            width={RAIL_WIDTH}
            collapsed={railStrip}
            onCollapse={(v) =>
              wide
                ? (setRailCollapsed(v), ls.set(RAIL_KEY, v ? "1" : "0"))
                : setRailPinned(!v)
            }
            status={d.railStatus}
            onRetry={d.railRetry}
            searchRef={a.railSearchRef}
          />
        )}
        <Box
          component="section"
          ref={runsRef}
          aria-label="Runs"
          tabIndex={phone ? 0 : undefined}
          sx={{
            flex: 1,
            minWidth: 0,
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            ...(phone && {
              overflowY: "auto",
              boxSizing: "border-box",
              "& [data-testid='tc-review-bar'] > .MuiStack-root": {
                height: "auto",
                minHeight: 44,
                flexWrap: "wrap",
                gap: 1,
                "& > *": { m: 0 },
                "& button": PHONE_TARGET,
                // The Rate label wraps whole instead of ellipsizing.
                "& [data-testid='tc-rate'], & [data-testid='tc-rate'] > span": {
                  whiteSpace: "normal",
                  overflowWrap: "anywhere",
                  textAlign: "left",
                  maxWidth: "100%",
                },
              },
              "& [data-testid='tc-inspect-strip']": {
                height: "auto",
                minHeight: 44,
                flexWrap: "wrap",
                gap: 1,
                "& button": { minHeight: 44, minWidth: 44 },
              },
            }),
          }}
        >
          {d.railNote && railStrip ? (
            // IT-R5 G4 P4 (rule 39): the rail is folded at this width, so
            // the widen note shows above the lanes.
            <Typography
              typography="s3"
              color="text.secondary"
              data-testid="tc-rail-note"
              sx={{
                px: 1.5,
                py: 0.25,
                flexShrink: 0,
                borderBottom: "1px solid",
                borderColor: "divider",
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {d.railNote}
            </Typography>
          ) : null}
          {!legacyCompare && d.pairOf && !d.cards ? (
            <RunStrip
              runs={d.pairRuns}
              laneIds={d.laneIds}
              cells={d.mrow?.cells}
              blind={Boolean(d.blind)}
              onCompare={(ids) => {
                const base = ids.includes(d.baselineId) ? d.baselineId : ids[0];
                if (ids.length === 2)
                  st.set({
                    baselineId: base,
                    cand: ids.find((x) => x !== base),
                  });
                else setLanes(ids);
              }}
            />
          ) : null}
          {body}
        </Box>
      </Box>
      {traceId ? (
        <TraceDetailDrawerV2
          traceId={traceId}
          open
          onClose={() => setTraceId(null)}
        />
      ) : null}
    </Box>
  );
}

Workspace.propTypes = { datasetId: PropTypes.string.isRequired };
