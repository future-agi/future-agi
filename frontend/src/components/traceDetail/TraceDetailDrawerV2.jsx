import React, {
  Suspense,
  lazy,
  useState,
  useCallback,
  useEffect,
  useMemo,
  useRef,
} from "react";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import PropTypes from "prop-types";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Chip,
  Collapse,
  Menu,
  MenuItem,
  Portal,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import Iconify from "src/components/iconify";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import {
  getTraceDetailErrorMessage,
  isSpanLimitTraceError,
} from "src/api/project/trace-detail-error";
import { endActionTimer, startActionTimer } from "src/utils/actionTimer";
import { useSharedIssueTrace } from "src/api/shared-links";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints, traceSkillsEndpoint } from "src/utils/axios";
import { modelCatalogQuery } from "src/api/model/model";
import { useCreatePromptDraft } from "src/api/develop/prompt";
import { getOutputFormatFromCatalogType } from "src/sections/develop-detail/RunPrompt/common";
import logger from "src/utils/logger";
import DrawerHeader from "./DrawerHeader";
import DeleteTracesDialog from "./DeleteTracesDialog";
import { TRACE_DELETE_NOTICE, useCanDeleteTraces } from "./traceDelete";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { TraceCustomDisplayCard } from "src/sections/projects/LLMTracing/TraceCustomDisplaySection";
import { CaptureCoverageNotice } from "./TraceDetailPanel";
import DrawerToolbar from "./DrawerToolbar";
import TraceDisplayPanel, { DEFAULT_VIEW_CONFIG } from "./TraceDisplayPanel";
import {
  useGetSavedViews,
  useCreateSavedView,
  useUpdateSavedView,
  useDeleteSavedView,
  useReorderSavedViews,
  getOwnViewNames,
  defaultViewNameFor,
  findOwnDefaultView,
} from "src/api/project/saved-views";
import { TRACE_DRAWER_TAB_TYPE } from "src/api/project/saved-view-types";
import {
  completeDrawerView,
  findSharedDrawerDefault,
  readOwnDrawerView,
  readTakenOverDefault,
  rememberTakenOverDefault,
  takesOverSharedDefault,
} from "./sharedDrawerView";
import { useAuthContext } from "src/auth/hooks";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";
import { useResponsive } from "src/hooks/use-responsive";
import SpanTreeTimeline from "./SpanTreeTimeline";
import SpanDetailPane from "./SpanDetailPane";
import LeftPanelSplit from "./TraceLeftPanel";
import TraceCallPanel from "./TraceCallPanel";
import { isAttachmentCall } from "./attachmentCall";
import { uuid } from "../attachments/contract";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import FalconAISidebar from "src/sections/falcon-ai/FalconAISidebar";
import {
  formatLatency,
  formatTokenCount,
  formatCost,
} from "src/sections/projects/LLMTracing/formatters";
import { enqueueSnackbar } from "notistack";
import { ShareDialog } from "src/components/share-dialog";
import AddToQueueDialog from "src/sections/annotations/queues/components/add-to-queue-dialog";
import AddDataset from "src/components/traceDetailDrawer/addToDataset/add-dataset";
import AnnotationSidebarContent from "src/components/traceDetailDrawer/AnnotationSidebarContent";
import AddLabelDrawer from "src/components/traceDetailDrawer/AddLabelDrawer";
import { buildTraceAnnotationSources } from "src/components/voiceAnnotationSources";
import AddTagsPopover from "./AddTagsPopover";
import SaveViewPopover from "./SaveViewDialog";
import { buildPromptConfigFromSpan } from "./promptFromSpan";
import { getSummaryRootSpanId } from "./traceUsageTotals";
import {
  resolveSpanField,
  spanMatchesFilter,
  splitSpanFilters,
} from "./spanFilterMatch";
import { useNavigate } from "react-router";
import { paths } from "src/routes/paths";
import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import ImagineTab from "src/components/imagine/ImagineTab";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import useImagineStore from "src/components/imagine/useImagineStore";
import ContentSkeleton from "src/components/content-skeleton";
import { Link as RouterLink } from "react-router-dom";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import {
  CONTENTS_MISMATCH,
  EVIDENCE,
  SKILLS_LOADED,
  askedFor,
  askedForVersion,
  failedLoadChip,
  versionName,
  ownName,
} from "src/sections/skills/runtime/runtimeCopy";
import {
  OBSERVE_SKILL_COPY,
  mapTraceSkillsDetail,
  skillRuntimeHref,
  traceSkillsChipText,
} from "src/sections/projects/LLMTracing/skillFilters";

const PANEL_WIDTH = "60vw";
const TRACE_DETAIL_OPEN_TIMER = "trace.detail.open";

const CREATE_PROMPT_ERROR = "Failed to create prompt. Please try again.";

const SPAN_FILTER_DEFAULT = {
  columnId: "",
  filterConfig: { filterType: "", filterOp: "", filterValue: "" },
};

export function TraceDetailSpanFilterPanel({
  anchorEl,
  open,
  onClose,
  currentFilters,
  onApply,
  projectId,
}) {
  return (
    <TraceFilterPanel
      anchorEl={anchorEl}
      open={open}
      onClose={onClose}
      currentFilters={currentFilters}
      onApply={onApply}
      projectId={projectId}
      source="traces"
      tab="spans"
      propertyNamespace="traces"
      attributeSource="spans"
      isSpansView
      excludeFieldIds={["service_name", "environment", "release"]}
      // The drawer filters spans on the client; SKILL items are list filters.
      skillFields={false}
    />
  );
}

TraceDetailSpanFilterPanel.propTypes = {
  anchorEl: PropTypes.any,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  currentFilters: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
  projectId: PropTypes.string,
};

const ACTION_ITEMS = [
  {
    id: "dataset",
    label: "Move to dataset",
    icon: "solar:database-linear",
  },
  {
    id: "workbench",
    label: "Iterate in prompt workbench",
    icon: "solar:pen-new-square-linear",
    spanTypes: ["llm"],
  },
  {
    id: "playground",
    label: "Iterate in agent playground",
    icon: "solar:gamepad-linear",
  },
  { id: "tags", label: "Add Tags", icon: "solar:tag-linear" },
  { id: "annotate", label: "Annotate", icon: "solar:chat-round-line-linear" },
  {
    id: "queue",
    label: "Add to annotation queue",
    icon: "solar:list-plus-linear",
  },
];

// The actions that write, which the server refuses a Viewer: they stay
// listed, switched off, and say why. Annotate also reads what others noted,
// so it opens for everyone.
const VIEWER_OFF_ACTIONS = {
  dataset: "move traces to a dataset",
  workbench: "create prompts",
  playground: "create agents",
  tags: "add tags",
  queue: "add to an annotation queue",
};

// A call whose recording is an attachment (LiveKit, Pipecat) can also open
// as the Voice Observability left panel. The tab is pinned beside Trace and
// is never a saved view.
const CALL_TAB = {
  id: "conversation",
  label: "Conversation",
  icon: "solar:chat-round-line-linear",
  isDefault: true,
};

// What an opener wants read first (`front`), before the trace itself.
const FRONT_TAB = {
  id: "front",
  label: "Conversation",
  icon: "solar:chat-round-line-linear",
  isDefault: true,
};

function getSpan(entry) {
  return entry?.observation_span || {};
}

// ── Skills loaded (SKILL-TRACES §7.2, UX-04, UX-13) ─────────────────────
// One chip in the drawer's chip row: "Skills: refund-policy v3, tone v1",
// with "· 1 failed to load". It expands into rows ordered by first load; the
// open state is remembered per viewer. Reads §6.6 endpoint 7 once per trace.

// The agent panel (§7.5, lane ST10) loads only when an agent is opened.
const AgentPanel = lazy(() => import("src/sections/skills/runtime/AgentPanel"));
// The §3.4 agent key [project, service, agent] as AgentPanel's input (the
// same mapping as its agentPanelInput, kept here so the drawer does not load
// the Skills runtime module until an agent is opened).
const agentFromKey = (key, name) => ({
  projectId: key[0],
  service: key[1] ?? "",
  agentName: key[2] ?? "",
  name: name || key[2] || key[1] || undefined,
  nameSource: key[2] ? "agent" : key[1] ? "service" : "project",
});

const SKILLS_EXPANDED_KEY = "trace-detail-skills-expanded";
const readExpanded = () => {
  try {
    return localStorage.getItem(SKILLS_EXPANDED_KEY) === "1";
  } catch {
    return false;
  }
};
const writeExpanded = (value) => {
  try {
    localStorage.setItem(SKILLS_EXPANDED_KEY, value ? "1" : "0");
  } catch {
    /* per-viewer convenience only */
  }
};

export function useTraceSkillsDetail({ traceId, projectId, enabled }) {
  const query = useQuery({
    queryKey: ["observe", "trace-skills-detail", projectId, traceId],
    queryFn: async ({ signal }) => {
      const url = traceSkillsEndpoint();
      const detail = {
        skills: [],
        failed: [],
        contexts: [],
        linked_not_loaded: [],
        linked_version_differences: [],
      };
      let cursor;
      const seenCursors = new Set();
      do {
        const response = await axios.post(
          url,
          {
            projection: "detail",
            project_id: projectId,
            trace_id: traceId,
            ...(cursor ? { cursor } : {}),
          },
          { signal },
        );
        const page = response.data.result;
        for (const key of [
          "skills",
          "failed",
          "contexts",
          "linked_not_loaded",
        ]) {
          detail[key].push(...page[key]);
        }
        detail.linked_version_differences.push(
          ...(page.linked_version_differences ?? []),
        );
        detail.coverage = page.coverage;
        cursor = page.next_cursor;
        if (cursor && (seenCursors.has(cursor) || seenCursors.size >= 100)) {
          throw new Error("Trace skills pagination did not complete.");
        }
        if (cursor) seenCursors.add(cursor);
      } while (cursor);
      return mapTraceSkillsDetail(detail);
    },
    enabled: Boolean(enabled && traceId && projectId),
    retry: false,
    staleTime: 60 * 1000,
    meta: { errorHandled: true },
  });
  return query;
}

export function TraceSkillsStrip({ query, onSelectSpan }) {
  const [expanded, setExpanded] = useState(readExpanded);
  const [agent, setAgent] = useState(null);
  const toggle = () =>
    setExpanded((previous) => {
      writeExpanded(!previous);
      return !previous;
    });
  if (query.isPending && query.fetchStatus !== "idle") {
    return (
      <Box sx={{ px: 2, py: 0.75 }}>
        <Skeleton
          variant="rounded"
          width={180}
          height={22}
          aria-label={SKILLS_LOADED}
        />
      </Box>
    );
  }
  if (query.isError) {
    return (
      <Box sx={{ px: 2, py: 0.75 }}>
        <Chip
          size="small"
          variant="outlined"
          label={OBSERVE_SKILL_COPY.skillsUnavailable}
          onDelete={() => query.refetch()}
          deleteIcon={
            <Iconify
              icon="solar:refresh-linear"
              width={13}
              aria-label={OBSERVE_SKILL_COPY.retry}
            />
          }
        />
      </Box>
    );
  }
  const detail = query.data;
  const chipText = traceSkillsChipText(detail);
  if (!chipText) return null;
  const failedCount = detail.failed.length;
  return (
    <Box
      sx={{
        px: 2,
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Chip
        size="small"
        clickable
        onClick={toggle}
        aria-expanded={expanded}
        data-trace-skills-chip=""
        label={chipText}
        color={failedCount && !detail.skills.length ? "error" : "default"}
        variant="outlined"
        icon={
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={11}
          />
        }
        sx={{ maxWidth: "100%" }}
      />
      <Collapse in={expanded} unmountOnExit>
        <Stack
          component="ul"
          aria-label={SKILLS_LOADED}
          spacing={0.5}
          sx={{ listStyle: "none", m: 0, mt: 1, p: 0 }}
        >
          {detail.skills.map((row) => {
            const asked =
              row.requestedLabel != null
                ? askedFor(row.requestedLabel)
                : row.requestedVersion != null
                  ? askedForVersion(row.requestedVersion)
                  : null;
            const howHref = skillRuntimeHref(row.skillId, row.version);
            const agentInput = row.agentKey
              ? agentFromKey(row.agentKey, row.agent)
              : null;
            return (
              <Stack
                component="li"
                key={`${row.versionId || row.name}:${row.agent || ""}:${row.evidence || ""}`}
                direction="row"
                spacing={1}
                alignItems="center"
                useFlexGap
                sx={{
                  flexWrap: "wrap",
                  px: 1,
                  py: 0.5,
                  borderRadius: "4px",
                  cursor: row.spanIds.length ? "pointer" : "default",
                  "&:hover": { bgcolor: "action.hover" },
                }}
                onClick={() => row.spanIds[0] && onSelectSpan(row.spanIds[0])}
              >
                <Typography variant="caption" sx={{ fontWeight: 600 }}>
                  {row.name || OBSERVE_SKILL_COPY.unknownSkill}
                </Typography>
                <Chip size="small" label={versionName(row.version)} />
                {asked && (
                  <Chip size="small" variant="outlined" label={asked} />
                )}
                {row.evidence && (
                  <Chip
                    size="small"
                    variant="outlined"
                    label={ownName(EVIDENCE, row.evidence, row.evidence)}
                  />
                )}
                {row.agent &&
                  (agentInput ? (
                    <Typography
                      variant="caption"
                      component="button"
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation();
                        setAgent(agentInput);
                      }}
                      sx={{
                        border: 0,
                        p: 0,
                        bgcolor: "transparent",
                        color: "primary.main",
                        cursor: "pointer",
                      }}
                    >
                      {row.agent}
                    </Typography>
                  ) : (
                    <Typography variant="caption" color="text.secondary">
                      {row.agent}
                    </Typography>
                  ))}
                {row.loads != null && (
                  <Typography variant="caption" color="text.secondary">
                    {OBSERVE_SKILL_COPY.loadsCount(row.loads)}
                  </Typography>
                )}
                {row.digestStatus && (
                  <Tooltip
                    title={
                      row.digestStatus === "mismatch"
                        ? CONTENTS_MISMATCH
                        : OBSERVE_SKILL_COPY.digestVerified
                    }
                  >
                    <Box component="span" sx={{ display: "inline-flex" }}>
                      <Iconify
                        icon={
                          row.digestStatus === "mismatch"
                            ? "solar:danger-triangle-linear"
                            : "solar:check-circle-linear"
                        }
                        width={14}
                        sx={{
                          color:
                            row.digestStatus === "mismatch"
                              ? "warning.main"
                              : "text.secondary",
                        }}
                        aria-label={
                          row.digestStatus === "mismatch"
                            ? CONTENTS_MISMATCH
                            : OBSERVE_SKILL_COPY.digestVerified
                        }
                      />
                    </Box>
                  </Tooltip>
                )}
                {howHref && (
                  <Typography
                    variant="caption"
                    component={RouterLink}
                    to={howHref}
                    onClick={(event) => event.stopPropagation()}
                    sx={{ color: "primary.main", ml: "auto" }}
                  >
                    {OBSERVE_SKILL_COPY.howVersionIsDoing(row.version)}
                  </Typography>
                )}
              </Stack>
            );
          })}
          {detail.failed.map((row, index) => (
            <Stack
              component="li"
              key={`failed:${row.skillName}:${index}`}
              direction="row"
              spacing={1}
              alignItems="center"
              sx={{
                px: 1,
                py: 0.5,
                borderRadius: "4px",
                color: "error.main",
                cursor: row.spanId ? "pointer" : "default",
                "&:hover": { bgcolor: "action.hover" },
              }}
              onClick={() => row.spanId && onSelectSpan(row.spanId)}
            >
              <Typography variant="caption" sx={{ color: "error.main" }}>
                {failedLoadChip(row.skillName, row.errorType || "other")}
              </Typography>
            </Stack>
          ))}
        </Stack>
        {detail.versionDifferences.map((row) => (
          <Typography
            key={JSON.stringify(row)}
            variant="caption"
            color="text.secondary"
            sx={{ display: "block", mt: 0.5, px: 1 }}
          >
            {`${row.name}: loaded ${row.loaded.map(versionName).join(", ")}; ${row.context} ${versionName(row.contextVersion)} links to ${versionName(row.linked)}.`}
          </Typography>
        ))}
        {detail.linkedNotLoaded.length > 0 && detail.context && (
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ display: "block", mt: 0.5, px: 1 }}
          >
            {OBSERVE_SKILL_COPY.linkedNotLoaded({
              context: detail.context.name || OBSERVE_SKILL_COPY.context,
              version: detail.context.version,
              names: detail.linkedNotLoaded,
            })}
          </Typography>
        )}
        {detail.context && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ mt: 0.5, px: 1 }}
          >
            <Typography variant="caption" color="text.secondary">
              {OBSERVE_SKILL_COPY.context}
            </Typography>
            <Typography
              variant="caption"
              component={RouterLink}
              to={`/dashboard/skills/contexts/${detail.context.id}`}
              sx={{ color: "primary.main" }}
            >
              {detail.context.name ||
                OBSERVE_SKILL_COPY.shortId(detail.context.id)}
              {detail.context.version != null
                ? ` ${versionName(detail.context.version)}`
                : ""}
            </Typography>
            {(detail.context.bindingName || detail.context.bindingId) && (
              <Chip
                size="small"
                variant="outlined"
                label={`${OBSERVE_SKILL_COPY.connectedApp}: ${detail.context.bindingName || OBSERVE_SKILL_COPY.shortId(detail.context.bindingId)}`}
              />
            )}
          </Stack>
        )}
      </Collapse>
      {agent && (
        <Suspense fallback={null}>
          <AgentPanel open onClose={() => setAgent(null)} agent={agent} />
        </Suspense>
      )}
    </Box>
  );
}

TraceSkillsStrip.propTypes = {
  query: PropTypes.object.isRequired,
  onSelectSpan: PropTypes.func.isRequired,
};

const TraceDetailDrawerV2 = ({
  traceId,
  open,
  onClose,
  projectId,
  clusterId = null,
  defaultCompressed = false,
  testExecutionId,
  onPrev,
  onNext,
  hasPrev = true,
  hasNext = true,
  initialFullscreen = false,
  initialSpanId = null,
  keepInitialSpanVisible = false,
  initialEvalFocus = false,
  refreshParentGrid,
  hideOpenInNewTab = false,
  disablePortal = false,
  readOnly = false,
  sharedToken = null,
  displayTemplate = null,
  // Offer Delete trace in the header. Only a host that lists the project's
  // traces turns it on, so it can refresh that list after a delete.
  allowDelete = false,
  // Opened over a screen that had the focus: the drawer takes it, and closing
  // gives it back to what it was opened from (SideDrawer), or where that is
  // gone to what `focusBack` answers.
  takesFocus = false,
  focusBack,
  // Why this trace is open, above its tabs.
  notice = null,
  // What the opener wants read first, in a tab before Trace that is shown on
  // opening: a function handed { trace, entries, isLoading }. A call has its
  // own Conversation tab and takes none.
  front = null,
  // What a screen reader calls the drawer, for an opener that moves the focus
  // into it.
  ariaLabel,
  // Open with the annotation form at hand.
  initialAnnotate = false,
}) => {
  // The panel, once it is there: it comes a moment after the drawer.
  const [panel, setPanel] = useState(null);
  useEffect(() => {
    if (!open || !takesFocus || !panel) return undefined;
    const take = () => panel.focus({ preventScroll: true });
    take();
    if (panel.contains(document.activeElement)) return undefined;
    // Opened again it is hidden for a moment still, and takes no focus.
    const timer = setTimeout(take);
    return () => clearTimeout(timer);
  }, [open, takesFocus, panel]);
  const navigate = useNavigate();
  const canDeleteTraces = useCanDeleteTraces();
  const { canEdit } = useObserveProjectPermissions();
  // The person's role, unlike `readOnly`: a drawer opened as a shared view.
  const isViewer = !useCanStartRuns() || !canEdit;
  const canWrite = !readOnly && !isViewer;
  const viewsReadOnly = !canWrite;
  const viewReason = isViewer ? viewerCant("save or share views") : undefined;
  const [deleteTraceOpen, setDeleteTraceOpen] = useState(false);
  const deletable = Boolean(allowDelete && !readOnly && traceId && projectId);

  const { mutate: createPromptDraft, isPending: isCreatingDraft } =
    useCreatePromptDraft({
      onSuccess: (res) => {
        const newId =
          res?.data?.result?.rootTemplate ||
          res?.data?.result?.root_template ||
          res?.data?.result?.id;
        if (newId) {
          navigate(`/dashboard/workbench/create/${newId}?tab=Playground`);
        }
      },
      onError: () => {
        enqueueSnackbar(CREATE_PROMPT_ERROR, {
          variant: "error",
        });
      },
    });

  const { mutate: createGraphFromTrace, isPending: isCreatingGraph } =
    useMutation({
      mutationFn: (body) =>
        axios.post(endpoints.agentPlayground.createGraphFromTrace, body),
      onSuccess: (res) => {
        const result = res?.data?.result;
        if (result?.graph_id || result?.graphId) {
          const graphId = result.graph_id || result.graphId;
          const versionId = result.version_id || result.versionId;
          navigate(
            `/dashboard/agents/playground/${graphId}/build?version=${versionId}`,
          );
        }
      },
      onError: () => {
        enqueueSnackbar("Failed to create agent graph from trace.", {
          variant: "error",
        });
      },
    });

  const [selectedSpanId, setSelectedSpanId] = useState(null);
  const [viewMode, setViewMode] = useState(() => {
    try {
      const raw = localStorage.getItem(`trace-view-default-${projectId}`);
      return raw ? JSON.parse(raw).viewMode || "tree" : "tree";
    } catch {
      return "tree";
    }
  });
  const [leftPanelWidth, setLeftPanelWidth] = useState(40); // percentage
  const [actionsAnchorEl, setActionsAnchorEl] = useState(null);
  const [isFullscreen, setIsFullscreen] = useState(initialFullscreen);
  const [drawerWidth, setDrawerWidth] = useState(60); // percentage of viewport
  const isPhone = useResponsive("down", "sm");
  const [shareDialogOpen, setShareDialogOpen] = useState(false);

  // When the Falcon sidebar is open (e.g. user clicked "Fix with Falcon"),
  // the trace drawer slides left by SIDEBAR_WIDTH so the sidebar is visible
  // on the right instead of being hidden behind this drawer.
  const isFalconOpen = useFalconStore((s) => s.isSidebarOpen);
  const falconOffsetPx = isFalconOpen ? FalconAISidebar.SIDEBAR_WIDTH : 0;

  // Action dialog/drawer state
  const [queueAnchorEl, setQueueAnchorEl] = useState(null);
  const [datasetDrawerOpen, setDatasetDrawerOpen] = useState(false);
  const [annotateDrawerOpen, setAnnotateDrawerOpen] = useState(() =>
    initialAnnotate ? { spanId: initialSpanId } : null,
  );
  const [addLabelDrawerOpen, setAddLabelDrawerOpen] = useState(false);
  const [tagsAnchorEl, setTagsAnchorEl] = useState(null);

  // Display panel state — load defaults from localStorage
  const storageKey = `trace-view-default-${projectId}`;
  const savedDefault = useMemo(
    () => readOwnDrawerView(storageKey),
    [storageKey],
  );
  // The Trace tab's display as it was last, for a browser that stores nothing.
  const traceViewStateRef = React.useRef(
    savedDefault ? { key: storageKey, config: savedDefault } : null,
  );

  const [displayAnchorEl, setDisplayAnchorEl] = useState(null);
  const [spanTypeFilter, setSpanTypeFilter] = useState(
    savedDefault?.spanTypeFilter ?? DEFAULT_VIEW_CONFIG.spanTypeFilter,
  );
  const [visibleMetrics, setVisibleMetrics] = useState(
    savedDefault?.visibleMetrics ?? DEFAULT_VIEW_CONFIG.visibleMetrics,
  );
  const [showAgentGraph, setShowAgentGraph] = useState(
    savedDefault?.showAgentGraph ?? DEFAULT_VIEW_CONFIG.showAgentGraph,
  );

  // Span filter state — load from localStorage default if available
  const [spanFilters, setSpanFilters] = useState(
    () => savedDefault?.filters || [],
  );
  const [filterAnchorEl, setFilterAnchorEl] = useState(null);

  // ---------------------------------------------------------------------------
  // Saved Views — auto-save per tab
  // ---------------------------------------------------------------------------
  const { data: savedViewsData } = useGetSavedViews(
    readOnly ? null : projectId,
  );
  const { mutate: createSavedView } = useCreateSavedView(projectId);
  const { mutate: updateSavedView } = useUpdateSavedView(projectId);
  const { mutate: deleteSavedView } = useDeleteSavedView(projectId);
  const { mutate: reorderSavedViews } = useReorderSavedViews(projectId);

  // The list endpoint returns `custom_views`; memoized so it's a stable dep for
  // the callbacks below (a fresh `|| []` array each render would defeat them).
  const customViews = useMemo(
    () => savedViewsData?.custom_views ?? [],
    [savedViewsData],
  );
  const { user } = useAuthContext();
  // Inline duplicate-guard input: the current user's own view names.
  const ownViewNames = getOwnViewNames(customViews, user?.id);

  const [activeDrawerTab, setActiveDrawerTab] = useState("trace");
  const [deleteTabId, setDeleteTabId] = useState(null);
  // The Conversation view is layered over the Trace tab: saved views, their
  // auto-save and the defaults all still see "trace" while it is shown.
  const [callView, setCallView] = useState(false);
  // Layered like it, and kept while the opener goes from trace to trace.
  const [frontView, setFrontView] = useState(true);
  useEffect(() => {
    if (activeDrawerTab !== "trace") setCallView(false);
  }, [activeDrawerTab]);

  const drawerTabs = useMemo(() => {
    const tabs = [
      {
        id: "trace",
        label: "Trace",
        icon: "solar:link-linear",
        isDefault: true,
      },
    ];
    // Only show "imagine" tabs in the trace detail drawer — "traces" tabs belong to the list page
    customViews
      .filter((v) => (v.tab_type || v.tabType) === "imagine")
      .forEach((v) => {
        tabs.push({
          id: v.id,
          label: v.name,
          icon: "solar:stars-minimalistic-linear",
          isDefault: false,
          config: v.config,
          visibility: v.visibility,
          tabType: "imagine",
          canClose: !viewsReadOnly && v.can_delete !== false,
          canDelete: !viewsReadOnly && v.can_delete !== false,
        });
      });
    // Include the unsaved Imagine tab so it appears in the toolbar with a close button
    if (activeDrawerTab === "__new_imagine__") {
      tabs.push({
        id: "__new_imagine__",
        label: "Imagine",
        icon: "solar:stars-minimalistic-linear",
        isDefault: false,
        tabType: "imagine",
      });
    }
    return tabs;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [customViews, activeDrawerTab, viewsReadOnly]);

  const applyDrawerView = useCallback((view) => {
    const next = completeDrawerView(view);
    setViewMode(next.viewMode);
    setSpanTypeFilter(next.spanTypeFilter);
    setVisibleMetrics(next.visibleMetrics);
    setShowAgentGraph(next.showAgentGraph);
    setSpanFilters(next.filters);
  }, []);

  // The display a member set for everyone. The views arrive after the drawer
  // opens, so it is taken over then, and each version is looked at once: a
  // change made in the open drawer is never undone by it.
  const sharedDefault = useMemo(
    () => (readOnly ? null : findSharedDrawerDefault(customViews)),
    [customViews, readOnly],
  );
  const lookedAtSharedRef = React.useRef(null);
  useEffect(() => {
    if (!sharedDefault || activeDrawerTab !== "trace") return;
    const version = `${projectId}|${sharedDefault.at}`;
    if (lookedAtSharedRef.current === version) return;
    lookedAtSharedRef.current = version;
    const current = {
      viewMode,
      spanTypeFilter,
      visibleMetrics,
      showAgentGraph,
      filters: spanFilters,
    };
    const takenOver = readTakenOverDefault(projectId);
    if (
      !takesOverSharedDefault({ shared: sharedDefault, takenOver, current })
    ) {
      return;
    }
    rememberTakenOverDefault(projectId, sharedDefault);
    applyDrawerView(sharedDefault.view);
  }, [
    sharedDefault,
    activeDrawerTab,
    projectId,
    viewMode,
    spanTypeFilter,
    visibleMetrics,
    showAgentGraph,
    spanFilters,
    applyDrawerView,
  ]);

  // Apply saved view config when switching tabs
  const handleTabChange = useCallback(
    (tabId) => {
      setActiveDrawerTab(tabId);
      if (tabId === "trace") {
        // Back to the person's own display, as the Trace tab last stored it,
        // or as this drawer remembers it when storage fails.
        const remembered =
          traceViewStateRef.current?.key === storageKey
            ? traceViewStateRef.current.config
            : null;
        applyDrawerView(readOwnDrawerView(storageKey) || remembered);
        return;
      }
      const tab = drawerTabs.find((t) => t.id === tabId);
      if (tab?.config) {
        const display = tab.config.display || tab.config;
        if (display.viewMode) setViewMode(display.viewMode);
        if (display.spanTypeFilter !== undefined)
          setSpanTypeFilter(display.spanTypeFilter);
        if (display.visibleMetrics) setVisibleMetrics(display.visibleMetrics);
        if (display.showAgentGraph !== undefined)
          setShowAgentGraph(display.showAgentGraph);
        setSpanFilters(tab.config.filters || []);
      }
    },
    [drawerTabs, storageKey, applyDrawerView],
  );

  // Auto-save display settings when they change (debounced)
  const autoSaveTimerRef = React.useRef(null);
  useEffect(() => {
    if (activeDrawerTab === "trace") {
      // For default tab, persist to localStorage (display + filters)
      const config = {
        viewMode,
        spanTypeFilter,
        visibleMetrics,
        showAgentGraph,
        filters: spanFilters,
      };
      traceViewStateRef.current = { key: storageKey, config };
      try {
        localStorage?.setItem(storageKey, JSON.stringify(config));
      } catch {
        // Storage can be unavailable in restricted/private environments.
      }
      return;
    }
    // Skip auto-save for imagine tabs (they save via their own Save View button)
    if (isImagineActive || viewsReadOnly) return;
    const activeView = customViews.find((v) => v.id === activeDrawerTab);
    if (activeView && activeView.can_edit === false) return;
    // For custom tabs, auto-save to backend (debounced)
    if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    autoSaveTimerRef.current = setTimeout(() => {
      const config = {
        display: { viewMode, spanTypeFilter, visibleMetrics, showAgentGraph },
        filters: spanFilters,
      };
      updateSavedView({ id: activeDrawerTab, config });
    }, 1000);
    return () => {
      if (autoSaveTimerRef.current) clearTimeout(autoSaveTimerRef.current);
    };
  }, [
    viewMode,
    spanTypeFilter,
    visibleMetrics,
    showAgentGraph,
    spanFilters,
    activeDrawerTab,
    storageKey,
    updateSavedView,
  ]);

  // Reset view to the default for everyone, or the built-in one
  const handleResetView = useCallback(() => {
    const def = sharedDefault?.view ?? DEFAULT_VIEW_CONFIG;
    setViewMode(def.viewMode);
    setSpanTypeFilter(def.spanTypeFilter);
    setVisibleMetrics(def.visibleMetrics);
    setShowAgentGraph(def.showAgentGraph);
    // The filters a default has are part of it; without any, the person's stay.
    if (def.filters?.length) setSpanFilters(def.filters);
  }, [sharedDefault]);

  // "Set default for everyone" — on the Trace tab, the display members who
  // have not changed theirs get; on a saved view, the view becomes shared.
  const handleSetDefaultView = useCallback(() => {
    if (viewsReadOnly) return;
    const onDone = {
      onSuccess: () =>
        enqueueSnackbar("View set as default for everyone", {
          variant: "success",
        }),
      onError: (err) =>
        enqueueSnackbar(
          getRequestErrorMessage(err, "Failed to set view as default"),
          { variant: "error" },
        ),
    };

    if (activeDrawerTab !== "trace") {
      // Flip visibility only. This branch handles non-"trace" (imagine) tabs,
      // whose config is a different shape — resending the trace-shaped config
      // below would corrupt it (the same reason auto-save skips imagine tabs).
      updateSavedView({ id: activeDrawerTab, visibility: "project" }, onDone);
      return;
    }

    const config = {
      display: {
        viewMode,
        spanTypeFilter,
        visibleMetrics,
        showAgentGraph,
        filters: spanFilters,
      },
    };

    const onShared = {
      ...onDone,
      onSuccess: (response) => {
        // The person who set it follows it like everyone else, so a later
        // default of a teammate reaches them too.
        const at = response?.data?.result?.updated_at;
        if (at) {
          rememberTakenOverDefault(projectId, { at, view: config.display });
        }
        onDone.onSuccess();
      },
    };

    // The drawer's own tab type: a "traces" view belongs to the trace list,
    // whose "Default View" this would overwrite. Adopt the user's own drawer
    // default (a blind create would 400 on the name); a teammate's is never
    // overwritten, the one set last counts.
    const existingDefault = findOwnDefaultView(customViews, {
      tabType: TRACE_DRAWER_TAB_TYPE,
      userId: user?.id,
    });
    if (existingDefault) {
      updateSavedView(
        { id: existingDefault.id, visibility: "project", config },
        onShared,
      );
      return;
    }

    createSavedView(
      {
        project_id: projectId,
        name: defaultViewNameFor(TRACE_DRAWER_TAB_TYPE),
        tab_type: TRACE_DRAWER_TAB_TYPE,
        visibility: "project",
        config,
      },
      onShared,
    );
  }, [
    activeDrawerTab,
    viewMode,
    spanTypeFilter,
    visibleMetrics,
    showAgentGraph,
    spanFilters,
    projectId,
    customViews,
    user,
    updateSavedView,
    createSavedView,
    viewsReadOnly,
  ]);

  // Create new view from current config (called from "+" button or filter save)
  // Save View popover state
  const [saveViewAnchor, setSaveViewAnchor] = useState(null);
  const [isSavingView, setIsSavingView] = useState(false);

  const handleCreateView = useCallback((e) => {
    setSaveViewAnchor(e?.currentTarget || e || document.body);
  }, []);

  const handleSaveViewConfirm = useCallback(
    (name) => {
      setIsSavingView(true);
      const config = {
        display: { viewMode, spanTypeFilter, visibleMetrics, showAgentGraph },
        filters: spanFilters,
      };
      createSavedView(
        {
          project_id: projectId,
          name,
          tab_type: "traces",
          config,
        },
        {
          onSuccess: (res) => {
            enqueueSnackbar("View created", { variant: "success" });
            const newId = res?.data?.result?.id;
            if (newId) setActiveDrawerTab(newId);
            setSaveViewAnchor(null);
            setIsSavingView(false);
          },
          onError: (err) => {
            enqueueSnackbar(
              getRequestErrorMessage(err, "Failed to create view"),
              {
                variant: "error",
              },
            );
            setIsSavingView(false);
          },
        },
      );
    },
    [
      viewMode,
      spanTypeFilter,
      visibleMetrics,
      showAgentGraph,
      spanFilters,
      projectId,
      createSavedView,
    ],
  );

  // Close (delete) a custom view tab
  const handleCloseTab = useCallback((tabId) => {
    if (tabId === "trace") return;
    // Unsaved Imagine tab — just switch back, no API call needed
    if (tabId === "__new_imagine__") {
      setActiveDrawerTab("trace");
      return;
    }
    setDeleteTabId(tabId);
  }, []);

  // Create a new Imagine tab (temporary until saved)
  const handleCreateImagineTab = useCallback(() => {
    useImagineStore.getState().reset();
    setActiveDrawerTab("__new_imagine__");
  }, []);

  const issueScopeKey = `${traceId || ""}::${clusterId || ""}`;
  const [selectedIssue, setSelectedIssue] = useState({
    scopeKey: issueScopeKey,
    clusterId: clusterId || null,
  });
  const activeClusterId =
    selectedIssue.scopeKey === issueScopeKey
      ? selectedIssue.clusterId
      : clusterId || null;

  const queryClient = useQueryClient();
  // A shared issue's viewer may be signed out: read through the share token.
  const ownTrace = useGetTraceDetail(open && !sharedToken ? traceId : null, {
    projectId,
    testExecutionId,
    ...(activeClusterId ? { clusterId: activeClusterId } : {}),
  });
  const sharedTrace = useSharedIssueTrace(
    sharedToken,
    open && sharedToken ? traceId : null,
    ...(activeClusterId ? [{ clusterId: activeClusterId }] : []),
  );
  const asked = sharedToken ? sharedTrace : ownTrace;
  // Closed it asks for nothing any more. What it showed stays in it until it
  // has slid out.
  const last = useRef(null);
  if (open) last.current = { traceId, asked };
  const [isOut, setIsOut] = useState(!open);
  useEffect(() => {
    if (open) setIsOut(false);
  }, [open]);
  const slides = !open && !isOut && last.current?.traceId === traceId;
  const {
    data: traceData,
    isLoading,
    isError,
    error,
    isFetching,
    refetch,
  } = slides ? last.current.asked : asked;
  // A failed refresh must not present cached spans or totals as current data.
  const data = isError ? undefined : traceData;
  // Skills loaded in this trace (SKILL-TRACES §7.2), behind skillTraces.
  // Shared-link viewers are not signed in, so they never read it.
  const skillTracesEnabled = useSkillTracesEnabled();
  const traceSkillsQuery = useTraceSkillsDetail({
    traceId,
    projectId,
    enabled: open && skillTracesEnabled && !sharedToken,
  });
  const skillCoverage = traceSkillsQuery.data?.coverage ?? null;
  const accessDenied = error?.statusCode === 401 || error?.statusCode === 403;

  // Times opening a trace (or stepping to another one) until its spans are
  // on screen. The name carries no trace id so every open groups together.
  useEffect(() => {
    if (open && traceId) startActionTimer(TRACE_DETAIL_OPEN_TIMER);
  }, [open, traceId]);
  useEffect(() => {
    if (open && traceId && !isLoading) {
      endActionTimer(TRACE_DETAIL_OPEN_TIMER, isError ? "error" : "ok");
    }
  }, [open, traceId, isLoading, isError]);

  const handleRefresh = useCallback(() => {
    refetch();
  }, [refetch]);

  const rawSpans = data?.observation_spans;
  const summary = data?.summary;
  const graph = data?.graph;
  // A trace kept with an experiment's result (experiment_run_traces.py) is in
  // no project, so nothing that acts on a stored trace finds it: no link, tag,
  // annotation, queue or dataset row can be made from it here.
  const locked = readOnly || data?.trace?.metadata?.source === "recorded_trace";

  // Only an open, writable drawer outside a shared link, scoped to a project
  // UUID, offers the Conversation view, and only for a call recorded as an
  // attachment.
  const hasCall = useMemo(
    () =>
      open &&
      !readOnly &&
      !sharedToken &&
      uuid.safeParse(projectId).success &&
      isAttachmentCall(rawSpans),
    [open, readOnly, sharedToken, projectId, rawSpans],
  );
  const inCall = callView && hasCall && activeDrawerTab === "trace";
  const hasFront = Boolean(front) && !hasCall;
  const inFront =
    hasFront && frontView && !isError && activeDrawerTab === "trace";
  const isDetailRead = !inFront && !isError && !isLoading;
  const showTimeline = !inCall && viewMode === "timeline";
  const toolbarTabs = useMemo(() => {
    if (hasCall) return [drawerTabs[0], CALL_TAB, ...drawerTabs.slice(1)];
    return hasFront ? [FRONT_TAB, ...drawerTabs] : drawerTabs;
  }, [hasCall, hasFront, drawerTabs]);
  const handleToolbarTabChange = useCallback(
    (tabId) => {
      if (tabId === CALL_TAB.id) {
        if (activeDrawerTab !== "trace") handleTabChange("trace");
        setCallView(true);
        return;
      }
      if (tabId === FRONT_TAB.id) {
        if (activeDrawerTab !== "trace") handleTabChange("trace");
        setFrontView(true);
        return;
      }
      setCallView(false);
      setFrontView(false);
      // Leaving the Conversation view for Trace keeps the trace view as it
      // was, rather than resetting it to the defaults.
      if ((inCall || inFront) && tabId === "trace") return;
      handleTabChange(tabId);
    },
    [activeDrawerTab, handleTabChange, inCall, inFront],
  );

  // Apply span type filter + span filters to the tree
  // A caller that pins the span it opened (an evaluation's source span)
  // keeps that span in the tree whatever filters the user saved. The saved
  // filters themselves stay as they are. Without a pin this is null, so a
  // drawer that does not pin (Observe) keeps one spans identity when only the
  // opened span changes, and the Agent Graph keeps its node positions.
  const pinnedSpanId = keepInitialSpanVisible ? initialSpanId : null;
  const { applied: appliedSpanFilters, notApplied: notAppliedSpanFilters } =
    useMemo(() => splitSpanFilters(spanFilters), [spanFilters]);
  const spans = useMemo(() => {
    if (!rawSpans?.length) return rawSpans;

    // First apply span type filter from Display panel
    const hasTypeFilter =
      spanTypeFilter &&
      Array.isArray(spanTypeFilter) &&
      spanTypeFilter.length > 0;

    if (!hasTypeFilter && appliedSpanFilters.length === 0) return rawSpans;

    function matchesSpan(entry) {
      const span = getSpan(entry);
      if (pinnedSpanId && span.id === pinnedSpanId) return true;

      // Span type filter from Display panel
      if (hasTypeFilter) {
        const type = (span.observation_type || "").toLowerCase();
        if (!spanTypeFilter.some((t) => t.toLowerCase() === type)) return false;
      }

      // Span filters from Filter panel
      if (appliedSpanFilters.length === 0) return true;
      return appliedSpanFilters.every((f) => spanMatchesFilter(span, f));
    }

    function filterTree(entries) {
      if (!entries) return [];
      return entries
        .map((entry) => {
          const filteredChildren = filterTree(entry.children);
          const selfMatches = matchesSpan(entry);
          // Keep span if it matches OR any child matches (preserve tree structure)
          if (selfMatches || filteredChildren.length > 0) {
            return {
              ...entry,
              children: filteredChildren,
              _filterMatch: selfMatches,
            };
          }
          return null;
        })
        .filter(Boolean);
    }

    return filterTree(rawSpans);
  }, [rawSpans, appliedSpanFilters, spanTypeFilter, pinnedSpanId]);

  // Auto-select root span when trace data loads (or when trace changes).
  // If caller passed ``initialSpanId`` (e.g. opened from span-grid), prefer
  // that so the drawer lands on the clicked span.
  const rootSpanId = getSummaryRootSpanId(rawSpans);
  useEffect(() => {
    setSelectedSpanId(initialSpanId || rootSpanId || null);
  }, [traceId, rootSpanId, initialSpanId]);

  // Find selected span in tree. The Conversation view hides the trace
  // filters, so it looks in the unfiltered tree: a saved type filter must
  // not hide the span a conversation row opens.
  const detailSpans = inCall ? rawSpans : spans;
  const selectedSpanData = useMemo(() => {
    if (!selectedSpanId || !detailSpans) return null;
    function find(entries) {
      for (const entry of entries) {
        const span = getSpan(entry);
        if (span?.id === selectedSpanId) return entry;
        if (entry.children?.length) {
          const found = find(entry.children);
          if (found) return found;
        }
      }
      return null;
    }
    return find(detailSpans);
  }, [selectedSpanId, detailSpans]);

  const handleSelectSpan = useCallback((spanId) => {
    setSelectedSpanId((prev) => (prev === spanId ? null : spanId));
  }, []);

  // Evaluation-rollup "View span" is navigation, not a tree toggle. In
  // particular, viewing the already-selected root must keep the detail pane
  // visible instead of clearing the selection.
  const handleViewSpan = useCallback((spanId) => {
    setSelectedSpanId(spanId);
  }, []);

  const visibleActionItems = useMemo(() => {
    const span = selectedSpanData ? getSpan(selectedSpanData) : null;
    const type = (span?.observation_type || "").toLowerCase();
    return ACTION_ITEMS.filter(
      (item) => !item.spanTypes || item.spanTypes.includes(type),
    );
  }, [selectedSpanData]);

  const handleAction = useCallback(
    (actionId, anchorEl) => {
      if (actionId === "_open") {
        setActionsAnchorEl(anchorEl);
        return;
      }
      setActionsAnchorEl(null);

      const span = selectedSpanData ? getSpan(selectedSpanData) : null;
      // Off for a Viewer in the menu, and refused here however it was asked.
      const opensSavedPrompt =
        actionId === "workbench" &&
        Boolean(span?.prompt_template_id || span?.promptTemplateId);
      if (isViewer && VIEWER_OFF_ACTIONS[actionId] && !opensSavedPrompt) return;

      switch (actionId) {
        case "queue":
          setQueueAnchorEl(actionsAnchorEl);
          break;
        case "annotate":
          setAnnotateDrawerOpen({
            spanId: span?.id || null,
            spanName: span?.name || null,
            observationType: span?.observation_type || null,
          });
          break;
        case "dataset":
          setDatasetDrawerOpen(true);
          break;
        case "workbench": {
          if (!span) {
            enqueueSnackbar("Select a span first", { variant: "warning" });
            break;
          }
          const promptTemplateId =
            span.prompt_template_id || span.promptTemplateId;
          if (promptTemplateId) {
            navigate(
              `/dashboard/workbench/create/${promptTemplateId}?tab=Playground`,
            );
            break;
          }
          const promptConfig = buildPromptConfigFromSpan(span);
          const {
            messages,
            variableNames,
            model,
            provider,
            parameters,
            responseFormat,
          } = promptConfig;
          (async () => {
            try {
              // Resolve the trace model to one catalog entry; set it only when sure
              // (exact or unique provider-scoped match), else leave it unset so the
              // "Select a model" flow handles it instead of a half-recognized model.
              let resolved = null;
              if (model) {
                try {
                  const data =
                    (await queryClient.fetchQuery(modelCatalogQuery(model))) ||
                    {};
                  const results = data.results || [];
                  const nameOf = (m) => m.model_name ?? "";
                  const provOf = (m) => (m.providers ?? "").toLowerCase();
                  // Catalog ids are LiteLLM-prefixed (vertex_ai/…, bedrock/<region>/…);
                  // the trace emits the provider-native id.
                  const baseName = (n) => n.slice(n.lastIndexOf("/") + 1);
                  const wantProv = provider?.toLowerCase();

                  // Exact model_name, preferring the trace's provider.
                  let match =
                    (wantProv &&
                      results.find(
                        (m) => nameOf(m) === model && provOf(m) === wantProv,
                      )) ||
                    results.find((m) => nameOf(m) === model);

                  // Else a unique prefix-stripped match within the provider;
                  // ambiguous (e.g. multi-region Bedrock) stays unresolved.
                  if (!match && !data.next) {
                    let cands = results.filter(
                      (m) => baseName(nameOf(m)) === model,
                    );
                    if (wantProv) {
                      const byProv = cands.filter(
                        (m) => provOf(m) === wantProv,
                      );
                      if (byProv.length) cands = byProv;
                    }
                    if (cands.length === 1) [match] = cands;
                  }

                  if (match) {
                    resolved = {
                      model_name: nameOf(match),
                      providers: match.providers ?? provider ?? "",
                      logoUrl: match.logo_url ?? "",
                      type: match.type ?? "",
                      isAvailable: match.is_available ?? false,
                    };
                  }
                } catch (err) {
                  logger.warn("workbench model catalog lookup failed", err);
                }
              }
              const configuration = {
                ...parameters,
                output_format: getOutputFormatFromCatalogType(resolved?.type),
                // Set explicitly — the selector defaults to JSON when unset.
                response_format: responseFormat,
                ...(resolved && {
                  model: resolved.model_name,
                  model_detail: resolved,
                }),
              };
              createPromptDraft({ configuration, messages, variableNames });
            } catch {
              enqueueSnackbar(CREATE_PROMPT_ERROR, {
                variant: "error",
              });
            }
          })();
          break;
        }
        case "playground":
          if (traceId) {
            // A trace id can be held by several projects: build from this
            // drawer's copy, as its detail read is pinned.
            createGraphFromTrace({
              trace_id: traceId,
              ...(projectId && { project_id: projectId }),
            });
          }
          break;
        case "tags":
          setTagsAnchorEl(anchorEl || document.body);
          break;
        default:
          enqueueSnackbar(`${actionId} — coming soon`, { variant: "info" });
      }
    },
    [
      selectedSpanData,
      projectId,
      navigate,
      createPromptDraft,
      createGraphFromTrace,
      traceId,
      actionsAnchorEl,
      queryClient,
      isViewer,
    ],
  );

  // Resizable divider drag handler
  const handleDragStart = useCallback(
    (e) => {
      e.preventDefault();
      const startX = e.clientX;
      const startWidth = leftPanelWidth;
      const drawer = e.target.closest("[data-drawer-content]");
      if (!drawer) return;
      const drawerWidth = drawer.offsetWidth;

      const onMouseMove = (moveEvent) => {
        const diff = moveEvent.clientX - startX;
        const newPct = startWidth + (diff / drawerWidth) * 100;
        setLeftPanelWidth(Math.min(70, Math.max(20, newPct)));
      };
      const onMouseUp = () => {
        document.removeEventListener("mousemove", onMouseMove);
        document.removeEventListener("mouseup", onMouseUp);
      };
      document.addEventListener("mousemove", onMouseMove);
      document.addEventListener("mouseup", onMouseUp);
    },
    [leftPanelWidth],
  );

  const isImagineActive =
    activeDrawerTab === "__new_imagine__" ||
    drawerTabs.find((t) => t.id === activeDrawerTab)?.tabType === "imagine";

  return (
    // A persistent drawer renders in place, not in a portal. Opened from
    // inside another drawer (a session's View Trace), it would sit inside that
    // drawer's panel and be hidden with it when the drawer stack covers it.
    // A modal host can instead keep it inside its own focus/ARIA boundary.
    <Portal disablePortal={disablePortal}>
      <SideDrawer
        size="lg"
        open={open}
        onClose={onClose}
        focusBack={focusBack}
        variant="persistent"
        SlideProps={{ onExited: () => setIsOut(true) }}
        PaperProps={{
          ...(takesFocus && {
            ref: setPanel,
            role: "dialog",
            "aria-label": "Trace",
            tabIndex: -1,
          }),
          // The opener's own name for it goes before that.
          ...(ariaLabel && { role: "dialog", "aria-label": ariaLabel }),
          sx: {
            "&:focus-visible": { outline: "none" },
            width:
              isFullscreen || isPhone
                ? `calc(100vw - ${falconOffsetPx}px)`
                : `${drawerWidth}vw`,
            maxWidth: "100vw",
            height: "100vh",
            position: "fixed",
            right: `${falconOffsetPx}px`,
            borderRadius: 0,
            display: "flex",
            flexDirection: "column",
            borderLeft: isFullscreen ? "none" : "1px solid",
            borderColor: "divider",
            transition: "none",
          },
        }}
        ModalProps={{
          BackdropProps: { style: { backgroundColor: "transparent" } },
        }}
      >
        {/* Resize handle — left edge */}
        {!isFullscreen && !isPhone && (
          <Box
            onMouseDown={(e) => {
              e.preventDefault();
              const startX = e.clientX;
              const startWidth = drawerWidth;
              const onMove = (moveE) => {
                const diff = startX - moveE.clientX;
                const newWidth = startWidth + (diff / window.innerWidth) * 100;
                setDrawerWidth(Math.min(95, Math.max(30, newWidth)));
              };
              const onUp = () => {
                document.removeEventListener("mousemove", onMove);
                document.removeEventListener("mouseup", onUp);
                document.body.style.cursor = "";
                document.body.style.userSelect = "";
              };
              document.body.style.cursor = "col-resize";
              document.body.style.userSelect = "none";
              document.addEventListener("mousemove", onMove);
              document.addEventListener("mouseup", onUp);
            }}
            sx={{
              position: "absolute",
              left: 0,
              top: 0,
              bottom: 0,
              width: 4,
              cursor: "col-resize",
              zIndex: 10,
              "&:hover": { bgcolor: "primary.main", opacity: 0.3 },
            }}
          />
        )}

        {/* Header */}
        <DrawerHeader
          open={open}
          closeOnEscape={!initialFullscreen}
          traceId={traceId}
          projectId={projectId}
          onClose={onClose}
          onPrev={onPrev}
          onNext={onNext}
          hasPrev={hasPrev}
          hasNext={hasNext}
          // While the Conversation view is shown, J/K go to its transcript.
          navigationShortcuts={!inCall}
          onFullscreen={
            initialFullscreen
              ? undefined
              : () => setIsFullscreen((prev) => !prev)
          }
          isFullscreen={isFullscreen}
          onOpenNewTab={
            locked || initialFullscreen || hideOpenInNewTab
              ? undefined
              : () => {
                  if (traceId && projectId) {
                    window.open(
                      `/dashboard/observe/${projectId}/trace/${traceId}`,
                      "_blank",
                    );
                  }
                }
          }
          onDownload={() => {
            // Download raw trace data as JSON
            if (data) {
              const blob = new Blob([JSON.stringify(data, null, 2)], {
                type: "application/json",
              });
              const url = URL.createObjectURL(blob);
              const a = document.createElement("a");
              a.href = url;
              a.download = `trace-${traceId || "unknown"}.json`;
              a.click();
              URL.revokeObjectURL(url);
              enqueueSnackbar("Trace downloaded", { variant: "success" });
            }
          }}
          onShare={locked ? undefined : () => setShareDialogOpen(true)}
          onDelete={deletable ? () => setDeleteTraceOpen(true) : undefined}
          canDelete={canDeleteTraces}
          deleteDisabledReason={TRACE_DELETE_NOTICE}
        />

        {notice}

        {/* Toolbar — tab bar + filter/display/save buttons */}
        <DrawerToolbar
          tabs={toolbarTabs}
          activeTabId={
            inCall ? CALL_TAB.id : inFront ? FRONT_TAB.id : activeDrawerTab
          }
          readOnly={readOnly}
          canManageViews={!viewsReadOnly}
          onTabChange={handleToolbarTabChange}
          onCloseTab={handleCloseTab}
          onCreateTab={isViewer ? undefined : handleCreateView}
          createTabDisabledReason={viewReason}
          onCreateImagineTab={handleCreateImagineTab}
          onReorderTabs={
            viewsReadOnly
              ? undefined
              : (orderedIds) => {
                  // orderedIds are the new order for imagine tabs only. Merge with the
                  // other saved views (non-imagine) so their positions are preserved.
                  const imagineIdSet = new Set(orderedIds);
                  const imaginePosById = Object.fromEntries(
                    orderedIds.map((id, i) => [id, i]),
                  );
                  const allViews = customViews;
                  const nonImagine = allViews.filter(
                    (v) => !imagineIdSet.has(v.id),
                  );
                  const merged = [
                    ...nonImagine.map((v, i) => ({ id: v.id, position: i })),
                    ...orderedIds.map((id) => ({
                      id,
                      position: nonImagine.length + imaginePosById[id],
                    })),
                  ];
                  reorderSavedViews({ project_id: projectId, order: merged });
                }
          }
          onFilterOpen={(e) => setFilterAnchorEl(e?.currentTarget || e)}
          onDisplayOpen={(el) => setDisplayAnchorEl(el)}
          hasActiveFilter={spanFilters.length > 0}
          hideFilter={readOnly || inCall || inFront}
          hideDisplay={inCall || inFront}
        />

        {/* Display options popover — hidden on Imagine tab */}
        {!isImagineActive && (
          <TraceDisplayPanel
            anchorEl={displayAnchorEl}
            open={Boolean(displayAnchorEl)}
            onClose={() => setDisplayAnchorEl(null)}
            viewMode={viewMode}
            onViewModeChange={setViewMode}
            spanTypeFilter={spanTypeFilter}
            onSpanTypeFilterChange={setSpanTypeFilter}
            visibleMetrics={visibleMetrics}
            onToggleMetric={(metric) =>
              setVisibleMetrics((prev) => ({
                ...prev,
                [metric]: !prev[metric],
              }))
            }
            showAgentGraph={showAgentGraph}
            onToggleAgentGraph={() => setShowAgentGraph((prev) => !prev)}
            onResetView={handleResetView}
            onSetDefaultView={isViewer ? undefined : handleSetDefaultView}
            setDefaultDisabledReason={viewReason}
            hideSetDefault={readOnly}
          />
        )}

        {/* Span filter popover — hidden on Imagine tab */}
        {!isImagineActive && (
          <TraceDetailSpanFilterPanel
            anchorEl={filterAnchorEl}
            open={Boolean(filterAnchorEl)}
            onClose={() => setFilterAnchorEl(null)}
            currentFilters={spanFilters}
            onApply={(filters) => setSpanFilters(filters || [])}
            projectId={projectId}
          />
        )}

        {/* Active filter chips row — hidden on Imagine tab */}
        {!isImagineActive && !inCall && !inFront && spanFilters.length > 0 && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              px: 1.5,
              py: 0.5,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
              bgcolor: "background.default",
              gap: 0.5,
              minHeight: 32,
            }}
          >
            {/* Filter chips */}
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                flex: 1,
                flexWrap: "wrap",
                overflow: "hidden",
              }}
            >
              {spanFilters.map((f, idx) => {
                const isIgnored = resolveSpanField(f) === null;
                return (
                  <Box
                    key={idx}
                    title={
                      isIgnored
                        ? "Can't be applied inside a trace; ignored"
                        : undefined
                    }
                    sx={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: "4px",
                      px: 0.75,
                      py: 0.25,
                      bgcolor: "background.paper",
                      border: isIgnored ? "1px dashed" : "1px solid",
                      borderColor: "divider",
                      borderRadius: "4px",
                      fontSize: 11,
                      color: isIgnored ? "text.disabled" : "text.primary",
                      whiteSpace: "nowrap",
                    }}
                  >
                    <Iconify
                      icon="solar:filter-linear"
                      width={11}
                      color="text.disabled"
                    />
                    <span style={{ fontWeight: 500 }}>{f.field}</span>
                    <span style={{ color: "var(--text-secondary)" }}>
                      {f.operator || "is"}
                    </span>
                    <span style={{ fontWeight: 600 }}>
                      {Array.isArray(f.value) ? f.value.join(", ") : f.value}
                    </span>
                    <Iconify
                      icon="solar:close-linear"
                      width={11}
                      sx={{
                        cursor: "pointer",
                        color: "text.disabled",
                        "&:hover": { color: "text.primary" },
                      }}
                      onClick={() => {
                        setSpanFilters((prev) => {
                          const next = prev.filter((_, i) => i !== idx);
                          return next;
                        });
                      }}
                    />
                  </Box>
                );
              })}

              {/* + button to add more filters */}
              <Box
                onClick={(e) => setFilterAnchorEl(e.currentTarget)}
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  justifyContent: "center",
                  width: 22,
                  height: 22,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  cursor: "pointer",
                  color: "text.disabled",
                  "&:hover": {
                    bgcolor: "action.hover",
                    color: "text.secondary",
                  },
                }}
              >
                <Iconify icon="solar:add-linear" width={13} />
              </Box>
              {notAppliedSpanFilters.length > 0 && (
                <Typography
                  sx={{
                    fontSize: 11,
                    color: "text.disabled",
                    ml: 0.5,
                  }}
                >
                  {notAppliedSpanFilters.length === 1
                    ? "1 filter can't be applied inside a trace and is ignored"
                    : `${notAppliedSpanFilters.length} filters can't be applied inside a trace and are ignored`}
                </Typography>
              )}
            </Box>

            {/* Clear + Save */}
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                flexShrink: 0,
                ml: 1,
              }}
            >
              <Typography
                onClick={() => setSpanFilters([])}
                sx={{
                  fontSize: 11,
                  color: "text.secondary",
                  cursor: "pointer",
                  fontWeight: 500,
                  "&:hover": { color: "text.primary" },
                }}
              >
                Clear
              </Typography>
              <Typography
                onClick={() =>
                  enqueueSnackbar("View saved", { variant: "success" })
                }
                sx={{
                  fontSize: 11,
                  color: "text.secondary",
                  cursor: "pointer",
                  fontWeight: 500,
                  "&:hover": { color: "text.primary" },
                }}
              >
                Save
              </Typography>
            </Box>
          </Box>
        )}

        {!isError && !isLoading && (
          <CaptureCoverageNotice coverage={data?.capture_coverage} />
        )}
        {skillTracesEnabled && !sharedToken && isDetailRead && (
          <TraceSkillsStrip
            query={traceSkillsQuery}
            onSelectSpan={(spanId) => setSelectedSpanId(spanId)}
          />
        )}

        {/* Main content area */}
        <Box
          data-drawer-content
          sx={{
            flex: 1,
            display: "flex",
            flexDirection:
              isImagineActive || showTimeline || isPhone ? "column" : "row",
            overflow: "hidden",
          }}
        >
          {isError ? (
            <Box sx={{ p: 3, width: "100%" }}>
              {(() => {
                const statusCode = error?.statusCode;
                const isSpanLimit = isSpanLimitTraceError(error);
                const spanLimitMessage = isSpanLimit
                  ? getTraceDetailErrorMessage(error)
                  : "";
                const isRetryableError =
                  !accessDenied &&
                  !isSpanLimit &&
                  statusCode !== 400 &&
                  statusCode !== 401 &&
                  statusCode !== 403 &&
                  statusCode !== 404;
                return (
                  <Alert
                    severity="error"
                    action={
                      isRetryableError && (
                        <Button
                          color="inherit"
                          size="small"
                          onClick={handleRefresh}
                          disabled={isFetching}
                        >
                          {isFetching ? "Retrying…" : "Retry"}
                        </Button>
                      )
                    }
                  >
                    <AlertTitle>Unable to load trace</AlertTitle>
                    {isSpanLimit
                      ? spanLimitMessage ||
                        "This trace has more than 1,000 spans and cannot be opened in trace details. Filter the span list by this trace ID to view its spans."
                      : statusCode === 401
                        ? "Sign in again to view this trace."
                        : statusCode === 403
                          ? "You do not have permission to view this trace. Ask your workspace administrator for access."
                          : statusCode === 404
                            ? "This trace is no longer available or cannot be accessed from this view. Return to the trace list and select another trace."
                            : statusCode === 503
                              ? "The trace service is unavailable. Try again. If this continues, ask your administrator to check service availability and trace size limits."
                              : "The trace could not be loaded. Try again, or contact your administrator if the problem continues."}
                  </Alert>
                );
              })()}
            </Box>
          ) : inFront ? (
            front({
              trace: data?.trace,
              entries: data?.observation_spans,
              isLoading,
            })
          ) : isImagineActive ? (
            <ImagineTab
              traceId={traceId}
              projectId={projectId}
              traceData={{ trace: data?.trace, spans: rawSpans, summary, graph }}
              readOnly={activeDrawerTab !== "__new_imagine__"}
              canSave={!viewsReadOnly}
              savedViewId={
                activeDrawerTab !== "__new_imagine__" ? activeDrawerTab : null
              }
              savedWidgets={
                drawerTabs.find((t) => t.id === activeDrawerTab)?.config
                  ?.widgets
              }
              savedConversationId={
                drawerTabs.find((t) => t.id === activeDrawerTab)?.config
                  ?.conversation_id ||
                drawerTabs.find((t) => t.id === activeDrawerTab)?.config
                  ?.conversationId
              }
              onSaved={(viewId) => {
                queryClient.invalidateQueries({
                  queryKey: ["saved-views", projectId],
                });
                // Open the view just saved, so its analysis can run
                if (viewId) setActiveDrawerTab(viewId);
              }}
            />
          ) : isLoading ? (
            <Box
              sx={{
                flex: 1,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              }}
            >
              <ContentSkeleton variant="panel" />
            </Box>
          ) : showTimeline ? (
            /* ── Timeline layout: full-width timeline on top, detail panel on bottom ── */
            <>
              {displayTemplate && displayTemplate.enabled !== false && data && (
                <TraceCustomDisplayCard
                  traceData={{
                    trace: data?.trace,
                    summary,
                    span:
                      selectedSpanData?.observation_span ||
                      spans?.[0]?.observation_span ||
                      null,
                    observation_spans: data?.observation_spans,
                  }}
                  displayTemplate={displayTemplate}
                />
              )}
              {/* Top: Timeline (full width) */}
              <Box
                sx={{
                  flex: selectedSpanData ? "0 0 55%" : 1,
                  overflow: "auto",
                  borderBottom: selectedSpanData ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <SpanTreeTimeline
                  spans={spans}
                  selectedSpanId={selectedSpanId}
                  onSelectSpan={handleSelectSpan}
                  traceSummary={summary}
                  summaryRootSpanId={rootSpanId}
                />
              </Box>

              {/* Bottom: Span detail (appears when span clicked) */}
              {selectedSpanData && (
                <Box
                  sx={{
                    flex: 1,
                    overflow: "auto",
                    display: "flex",
                    flexDirection: "column",
                    minHeight: 0,
                  }}
                >
                  <SpanDetailPane
                    conversationTree={data?.observation_spans}
                    callRecording={hasCall}
                    entry={selectedSpanData}
                    allSpans={spans}
                    traceStartTime={
                      spans?.length ? getSpan(spans[0])?.start_time : null
                    }
                    isRootSpan={selectedSpanId === rootSpanId}
                    traceSummary={summary}
                    traceTags={data?.trace?.tags || []}
                    projectId={projectId}
                    onClose={() => setSelectedSpanId(null)}
                    onAction={locked ? undefined : handleAction}
                    canEdit={canWrite}
                    readOnly={locked}
                    onSelectSpan={handleViewSpan}
                    initialEvalFocus={initialEvalFocus}
                    drawerOpen={open}
                    skillCoverage={skillCoverage}
                  />
                </Box>
              )}
            </>
          ) : (
            /* ── Tree layout: left/right split ── */
            <>
              {/* Left Panel: Tree + Agent Graph with resizable split; in the
                  Conversation view, the call's Voice Observability panel */}
              {inCall ? (
                <Box
                  component="section"
                  aria-label="Conversation"
                  sx={{
                    width: isPhone ? "100%" : `${leftPanelWidth}%`,
                    ...(isPhone && { flexBasis: "40%", minHeight: 0 }),
                    minWidth: 0,
                    display: "flex",
                    flexDirection: "column",
                    overflow: "hidden",
                    [isPhone ? "borderBottom" : "borderRight"]: "1px solid",
                    borderColor: "divider",
                    flexShrink: 0,
                  }}
                >
                  <TraceCallPanel
                    traceId={traceId}
                    projectId={projectId}
                    spans={rawSpans}
                    onSelectSpan={handleViewSpan}
                  />
                </Box>
              ) : (
                <LeftPanelSplit
                  stacked={isPhone}
                  leftPanelWidth={leftPanelWidth}
                  viewMode={viewMode}
                  spans={spans}
                  selectedSpanId={selectedSpanId}
                  onSelectSpan={handleSelectSpan}
                  visibleMetrics={visibleMetrics}
                  setVisibleMetrics={setVisibleMetrics}
                  showAgentGraph={showAgentGraph}
                  onRefresh={handleRefresh}
                  traceIssues={data?.issues || []}
                  activeClusterId={
                    activeClusterId || data?.active_cluster_id || null
                  }
                  defaultCompressed={defaultCompressed}
                  onSelectIssue={(nextCid) => {
                    setSelectedIssue({
                      scopeKey: issueScopeKey,
                      clusterId: nextCid,
                    });
                    const target = (data?.issues || []).find(
                      (iss) => iss.cluster_id === nextCid,
                    );
                    if (target?.origin_span_id) {
                      setSelectedSpanId(target.origin_span_id);
                    }
                  }}
                  onOpenIssue={
                    readOnly || sharedToken
                      ? undefined
                      : (cid) => {
                          onClose?.();
                          navigate(paths.dashboard.errorFeed.detail(cid));
                        }
                  }
                  traceSummary={summary}
                  summaryRootSpanId={rootSpanId}
                />
              )}

              {/* Resizable divider with visual handle */}
              <Box
                onMouseDown={handleDragStart}
                sx={{
                  width: 8,
                  cursor: "col-resize",
                  bgcolor: "transparent",
                  flexShrink: 0,
                  display: isPhone ? "none" : "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  "&:hover": { "& .divider-dots": { opacity: 1 } },
                  "&:active": { "& .divider-dots": { opacity: 1 } },
                  transition: "background-color 150ms",
                }}
              >
                <Box
                  className="divider-dots"
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    gap: "3px",
                    opacity: 0.4,
                    transition: "opacity 150ms",
                  }}
                >
                  {[0, 1, 2, 3, 4, 5].map((i) => (
                    <Box
                      key={i}
                      sx={{
                        width: 3,
                        height: 3,
                        borderRadius: "50%",
                        bgcolor: "text.disabled",
                      }}
                    />
                  ))}
                </Box>
              </Box>

              {/* Right Panel: Span detail */}
              <Box
                sx={{
                  flex: 1,
                  minWidth: 0,
                  minHeight: 0,
                  overflow: "auto",
                  display: "flex",
                  flexDirection: "column",
                }}
              >
                {displayTemplate &&
                  displayTemplate.enabled !== false &&
                  data && (
                    <TraceCustomDisplayCard
                      traceData={{
                        trace: data?.trace,
                        summary,
                        span:
                          selectedSpanData?.observation_span ||
                          spans?.[0]?.observation_span ||
                          null,
                        observation_spans: data?.observation_spans,
                      }}
                      displayTemplate={displayTemplate}
                    />
                  )}
                {selectedSpanData ? (
                  <SpanDetailPane
                    conversationTree={data?.observation_spans}
                    callRecording={hasCall}
                    entry={selectedSpanData}
                    allSpans={detailSpans}
                    traceStartTime={
                      detailSpans?.length
                        ? getSpan(detailSpans[0])?.start_time
                        : null
                    }
                    isRootSpan={selectedSpanId === rootSpanId}
                    traceSummary={summary}
                    traceTags={data?.trace?.tags || []}
                    projectId={projectId}
                    onClose={() => setSelectedSpanId(null)}
                    onAction={locked ? undefined : handleAction}
                    canEdit={canWrite}
                    readOnly={locked}
                    onSelectSpan={handleViewSpan}
                    initialEvalFocus={initialEvalFocus}
                    drawerOpen={open}
                    skillCoverage={skillCoverage}
                  />
                ) : (
                  /* Summary when no span selected */
                  <Box
                    sx={{
                      p: 3,
                      textAlign: "center",
                      color: "text.secondary",
                      mt: 8,
                    }}
                  >
                    <Iconify
                      icon="solar:cursor-linear"
                      width={36}
                      sx={{ mb: 1, opacity: 0.5 }}
                    />
                    <Typography variant="body2" fontSize={11}>
                      Select a span to view details
                    </Typography>
                    {summary && (
                      <Box
                        sx={{
                          mt: 2,
                          display: "flex",
                          justifyContent: "center",
                          gap: 3,
                        }}
                      >
                        <Typography variant="caption">
                          {summary.totalSpans || summary.total_spans}{" "}
                          {(summary.totalSpans || summary.total_spans) === 1
                            ? "span"
                            : "spans"}
                        </Typography>
                        <Typography variant="caption">
                          {formatLatency(
                            summary.totalDurationMs ||
                              summary.total_duration_ms,
                          )}
                        </Typography>
                        <Typography variant="caption">
                          {formatTokenCount(summary.total_tokens)}{" "}
                          {data?.capture_coverage
                            ? "observed tokens"
                            : "tokens"}
                        </Typography>
                        <Typography variant="caption">
                          {data?.capture_coverage && "Observed cost: "}
                          {formatCost(summary.total_cost)}
                        </Typography>
                      </Box>
                    )}
                  </Box>
                )}
              </Box>
            </>
          )}
        </Box>

        {/* Actions context menu */}
        <Menu
          anchorEl={actionsAnchorEl}
          open={Boolean(actionsAnchorEl)}
          onClose={() => setActionsAnchorEl(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
          slotProps={{
            paper: {
              sx: {
                minWidth: 240,
                borderRadius: "8px",
                "& .MuiMenuItem-root": { fontSize: 11, gap: 1, py: 0.75 },
              },
            },
          }}
          // Arrow keys reach a Viewer's switched-off items and their reason.
          MenuListProps={{ disabledItemsFocusable: isViewer }}
        >
          {visibleActionItems.map((item) => {
            const span = selectedSpanData ? getSpan(selectedSpanData) : null;
            const opensSavedPrompt =
              item.id === "workbench" &&
              Boolean(span?.prompt_template_id || span?.promptTemplateId);
            const viewerOff = VIEWER_OFF_ACTIONS[item.id];
            if (isViewer && viewerOff && !opensSavedPrompt) {
              // aria-disabled keeps the item focusable and under the pointer,
              // so its reason can be read; a click or Enter does nothing.
              return (
                <Tooltip
                  key={item.id}
                  title={viewerCant(viewerOff)}
                  placement="left"
                  describeChild
                >
                  <MenuItem
                    aria-disabled="true"
                    disableRipple
                    sx={{
                      opacity: (theme) => theme.palette.action.disabledOpacity,
                      cursor: "default",
                      "&:hover": { backgroundColor: "transparent" },
                    }}
                  >
                    <Iconify icon={item.icon} width={14} />
                    {item.label}
                  </MenuItem>
                </Tooltip>
              );
            }
            return (
              <MenuItem
                key={item.id}
                onClick={(e) => handleAction(item.id, e.currentTarget)}
                disabled={
                  (item.id === "workbench" && isCreatingDraft) ||
                  (item.id === "playground" && isCreatingGraph)
                }
              >
                <Iconify icon={item.icon} width={14} />
                {item.id === "workbench" && isCreatingDraft
                  ? "Creating prompt..."
                  : item.id === "playground" && isCreatingGraph
                    ? "Creating agent graph..."
                    : item.label}
              </MenuItem>
            );
          })}
        </Menu>

        {/* Share Dialog */}
        {traceId && (
          <ShareDialog
            open={shareDialogOpen}
            onClose={() => setShareDialogOpen(false)}
            resourceType="trace"
            resourceId={traceId}
            projectId={projectId}
          />
        )}

        {/* Add to Annotation Queue Dialog */}
        {(() => {
          const isTraceQueueTarget =
            Boolean(traceId) &&
            (!selectedSpanId ||
              (selectedSpanId === rootSpanId && !initialSpanId));
          const spanName = selectedSpanData
            ? getSpan(selectedSpanData)?.name
            : null;
          return (
            <AddToQueueDialog
              anchorEl={queueAnchorEl}
              onClose={() => setQueueAnchorEl(null)}
              sourceType={isTraceQueueTarget ? "trace" : "observation_span"}
              sourceIds={
                isTraceQueueTarget
                  ? [traceId]
                  : selectedSpanId
                    ? [selectedSpanId]
                    : []
              }
              itemName={
                isTraceQueueTarget
                  ? data?.trace?.name || spanName || "Trace"
                  : spanName || "Trace"
              }
              projectId={projectId}
            />
          );
        })()}

        {/* Move to Dataset Drawer */}
        <AddDataset
          handleClose={() => setDatasetDrawerOpen(false)}
          actionToDataset={datasetDrawerOpen}
          spanId={selectedSpanId}
        />

        {/* Annotate Drawer — new sidebar UI */}
        <SideDrawer
          size="sm"
          overlay
          open={Boolean(annotateDrawerOpen)}
          onClose={() => setAnnotateDrawerOpen(null)}
          variant="temporary"
          PaperProps={{
            sx: {
              height: "100vh",
              borderRadius: 0,
            },
          }}
          ModalProps={{
            BackdropProps: { style: { backgroundColor: "rgba(0,0,0,0.1)" } },
          }}
        >
          <AnnotationSidebarContent
            sources={buildTraceAnnotationSources({
              traceId,
              spanId: annotateDrawerOpen?.spanId || rootSpanId,
              sessionId: data?.trace?.session,
              projectId,
            })}
            onClose={() => setAnnotateDrawerOpen(null)}
            onAddLabel={() => setAddLabelDrawerOpen(true)}
            onScoresChanged={() => {
              queryClient.invalidateQueries({
                queryKey: ["trace-detail", traceId],
              });
              if (annotateDrawerOpen?.spanId) {
                queryClient.invalidateQueries({
                  queryKey: ["span-annotation", annotateDrawerOpen.spanId],
                });
              }
              queryClient.invalidateQueries({
                queryKey: ["annotation-queues", "for-source"],
              });
              // The trace grid uses AG Grid's server-side row model with its
              // own row cache — invalidating React Query keys is not enough to
              // refresh the annotation column shown for this trace's row.
              // Ask the parent grid to refresh so the new annotation surfaces
              // without a full page reload.
              refreshParentGrid?.();
            }}
            showHeader
          />
        </SideDrawer>

        {/* Add Label Drawer — opens from AnnotationSidebarContent "+ Add Label" */}
        <AddLabelDrawer
          open={addLabelDrawerOpen}
          onClose={() => setAddLabelDrawerOpen(false)}
          projectId={projectId}
          onLabelsChanged={() => {
            queryClient.invalidateQueries({
              queryKey: ["trace-detail", traceId],
            });
            queryClient.invalidateQueries({
              queryKey: ["annotation-queues", "for-source"],
            });
          }}
        />

        {/* Add Tags Popover */}
        {!locked && canWrite && (
          <AddTagsPopover
            anchorEl={tagsAnchorEl}
            open={Boolean(tagsAnchorEl)}
            onClose={() => setTagsAnchorEl(null)}
            onSuccess={() => {
              refreshParentGrid?.();
            }}
            traceId={traceId}
            spanId={selectedSpanId}
            projectId={projectId}
            currentTags={
              selectedSpanData
                ? getSpan(selectedSpanData)?.tags || []
                : data?.trace?.tags || []
            }
          />
        )}

        {/* Save View Popover */}
        <SaveViewPopover
          anchorEl={saveViewAnchor}
          open={Boolean(saveViewAnchor)}
          onClose={() => setSaveViewAnchor(null)}
          onSave={handleSaveViewConfirm}
          isLoading={isSavingView}
          existingNames={ownViewNames}
        />

        {/* Delete tab confirmation dialog */}
        <ConfirmDialog
          open={Boolean(deleteTabId)}
          onClose={() => setDeleteTabId(null)}
          title="Delete view"
          content={`Are you sure you want to delete "${drawerTabs.find((t) => t.id === deleteTabId)?.label || "this view"}"? This action cannot be undone.`}
          action={
            <Button
              size="small"
              variant="contained"
              color="error"
              onClick={() => {
                const tabId = deleteTabId;
                setDeleteTabId(null);
                deleteSavedView(tabId, {
                  onSuccess: () => {
                    if (activeDrawerTab === tabId) setActiveDrawerTab("trace");
                    enqueueSnackbar("View deleted", { variant: "info" });
                  },
                  onError: () => {
                    enqueueSnackbar("Failed to delete view", {
                      variant: "error",
                    });
                  },
                });
              }}
            >
              Delete
            </Button>
          }
        />

        {/* Delete trace confirmation: on success the list refreshes and the
            drawer closes; a refusal keeps the drawer open with the reason. */}
        {deletable && (
          <DeleteTracesDialog
            open={deleteTraceOpen}
            onClose={() => setDeleteTraceOpen(false)}
            projectId={projectId}
            traceIds={[traceId]}
            traceName={data?.trace?.name || undefined}
            onDeleted={() => {
              setDeleteTraceOpen(false);
              refreshParentGrid?.();
              onClose?.();
            }}
            onOutcomeUnknown={() => {
              // The server may still be deleting it: only the list is read
              // again, the drawer stays open on the trace.
              setDeleteTraceOpen(false);
              refreshParentGrid?.();
            }}
          />
        )}
      </SideDrawer>
    </Portal>
  );
};

TraceDetailDrawerV2.propTypes = {
  allowDelete: PropTypes.bool,
  takesFocus: PropTypes.bool,
  focusBack: PropTypes.func,
  traceId: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string,
  clusterId: PropTypes.string,
  defaultCompressed: PropTypes.bool,
  testExecutionId: PropTypes.string,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  initialFullscreen: PropTypes.bool,
  initialSpanId: PropTypes.string,
  keepInitialSpanVisible: PropTypes.bool,
  initialEvalFocus: PropTypes.bool,
  refreshParentGrid: PropTypes.func,
  hideOpenInNewTab: PropTypes.bool,
  disablePortal: PropTypes.bool,
  readOnly: PropTypes.bool,
  sharedToken: PropTypes.string,
  displayTemplate: PropTypes.object,
  notice: PropTypes.node,
  front: PropTypes.func,
  ariaLabel: PropTypes.string,
  initialAnnotate: PropTypes.bool,
};

export default React.memo(TraceDetailDrawerV2);
