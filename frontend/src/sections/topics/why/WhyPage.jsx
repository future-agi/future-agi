import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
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
  Box,
  Button,
  Chip,
  IconButton,
  Link,
  ListItemIcon,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { paths } from "src/routes/paths";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { errorStatus } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import AlertDrawer from "./AlertDrawer";
import AskAboutChange from "./AskAboutChange";
import BehaviourSection from "./BehaviourSection";
import CauseRows from "./CauseRows";
import ChangeJourney from "./ChangeJourney";
import ChipPopover from "./ChipPopover";
import ScopeMenus from "./ScopeMenus";
import TopicEvidence from "./TopicEvidence";
import Hero from "./Hero";
import MarkExpectedButton from "./MarkExpectedButton";
import MethodPopover, { METHOD_TITLE } from "./MethodPopover";
import ReleaseMarkerDrawer from "./ReleaseMarkerDrawer";
import RuledOut from "./RuledOut";
import VerdictAction from "./VerdictAction";
import Waterfall from "./Waterfall";
import WhereItDropped from "./WhereItDropped";
import WhyDelta from "./WhyDelta";
import { useReleaseMarkers } from "./releaseMarkers";
import { alertOnOffer, alertPlan, useAlertEvals } from "./whyAlerts";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import { shareText } from "./whyList";
import {
  ACTION,
  ASK_ANSWER,
  LANE_ICON,
  OPEN_STATUSES,
  STATE,
  actionWorse,
  baselineWord,
  canMarkExpected,
  causeRows,
  changeDayWindows,
  changeIsWorse,
  changeOf,
  dayRange,
  deltaTip,
  eventById,
  filterText,
  formatAmount,
  formatPair,
  isFinalError,
  lowerIsWorse,
  metricLabel,
  openedFiltered,
  primaryAction,
  questionOf,
  ruledOutRows,
  scopeFilters,
  shortQuestionOf,
  shownConfidence,
  snapshotNotes,
  stripSources,
  timeOf,
  unitOf,
  useWhyExplanation,
  waterfallModel,
  whereModel,
} from "./whyApi";

// /dashboard/insights/:observeId/reports/why/:explanationId: one saved
// change explanation. The Topics workspace checks the project and
// holds the page's title, so the question here is a section heading.
// Under the answer: what caused how much, where it dropped, and the row to
// ask about the change.
//
// ?state=loading|error|empty|notfound previews those states; any other
// value is ignored.

const PREVIEWS = ["loading", "error", "empty", "notfound"];

const NOT_LICENSED = "Insights is not in your organization's plan or license";

function Frame({
  observeId,
  from,
  title,
  fullTitle,
  badge,
  actions,
  children,
}) {
  const navigate = useNavigate();
  const observe = from === "observe-graph";
  const back =
    from === "topics"
      ? paths.dashboard.insightsHub.overview(observeId)
      : from === "ask"
        ? `/dashboard/insights/${observeId}/ask`
        : paths.dashboard.insightsHub.whyList(observeId);
  const label = observe
    ? "Observe"
    : from === "weekly-changes"
      ? "What changed this week"
      : from === "topics"
        ? "Topics"
        : from === "ask"
          ? "Ask"
          : "Changes";
  return (
    <Box
      sx={{
        px: { xs: 2, md: 3 },
        pt: 2,
        pb: 5,
        maxWidth: 2400,
        mx: "auto",
        containerType: "inline-size",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1.5, minWidth: 0 }}
      >
        <Box
          component="nav"
          aria-label="Breadcrumb"
          sx={{ minWidth: 0, flex: "1 1 340px" }}
        >
          <Link
            component={RouterLink}
            to={observe ? paths.dashboard.observe : back}
            onClick={
              observe
                ? (event) => {
                    if (
                      event.metaKey ||
                      event.ctrlKey ||
                      event.shiftKey ||
                      event.altKey
                    )
                      return;
                    event.preventDefault();
                    navigate(-1);
                  }
                : undefined
            }
            variant="s1"
            underline="hover"
            color="text.secondary"
            aria-label={`Back to ${label}`}
            sx={{ display: "inline-flex", gap: 0.5, alignItems: "center" }}
          >
            <Iconify icon="solar:arrow-left-linear" width={14} />
            {label}
          </Link>
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            gap={1}
            sx={{ mt: 0.75 }}
          >
            <Typography
              variant="m1"
              component="h2"
              aria-label={fullTitle}
              title={fullTitle}
              sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
            >
              {title}
            </Typography>
            {badge}
          </Stack>
        </Box>
        {actions && (
          <Box sx={{ maxWidth: 1, alignSelf: "flex-end" }}>{actions}</Box>
        )}
      </Stack>
      {children}
    </Box>
  );
}

Frame.propTypes = {
  observeId: PropTypes.string,
  /**
   * location.state.from: "topics", "ask" or "weekly-changes".
   * Other origins return to the project’s saved changes.
   */
  from: PropTypes.string,
  title: PropTypes.node.isRequired,
  fullTitle: PropTypes.string.isRequired,
  badge: PropTypes.node,
  actions: PropTypes.node,
  children: PropTypes.node,
};

// The alert the verdict offers, once Alerts' list of the project's evals says
// an alert can watch it; nothing while that list loads or fails. Mounted
// only while the menu is open, so the list is read only then.
function AlertMenuItem({ candidate, projectId, onPick, ...other }) {
  const evals = useAlertEvals(projectId);
  // Only a list read since the menu opened confirms it: a list cached from
  // before, or a read again that is on its way or has failed, offers nothing.
  const current =
    evals.isSuccess && evals.isFetchedAfterMount && !evals.isFetching;
  const plan = alertOnOffer(candidate, current ? evals.data : undefined);
  if (!plan) return null;
  return (
    <MenuItem {...other} onClick={() => onPick(plan)}>
      <ListItemIcon>
        <Iconify icon="solar:bell-linear" width={16} />
      </ListItemIcon>
      {plan.label}
    </MenuItem>
  );
}

AlertMenuItem.propTypes = {
  /** alertPlan(explanation), before the eval list confirms it. */
  candidate: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  onPick: PropTypes.func.isRequired,
};

// The page's ⋯ menu, and the method popover it opens. `alertOffer` is the
// alert the verdict may offer (`{ candidate, projectId, onPick }`), or null.
function PageMenu({ onAddMarker, alertOffer = null }) {
  const [anchorEl, setAnchorEl] = useState(null);
  // The popover opens from the ⋯ button, which outlives the closed menu.
  const [methodAnchor, setMethodAnchor] = useState(null);
  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        aria-haspopup="menu"
        aria-expanded={Boolean(anchorEl)}
        onClick={(event) => setAnchorEl(event.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" />
      </IconButton>
      <Menu
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem
          onClick={() => {
            setAnchorEl(null);
            onAddMarker();
          }}
        >
          <ListItemIcon>
            <Iconify icon={LANE_ICON.agent} width={16} />
          </ListItemIcon>
          Add a release marker
        </MenuItem>
        {/* After the first item, which takes the menu's focus. */}
        {alertOffer && (
          <AlertMenuItem
            candidate={alertOffer.candidate}
            projectId={alertOffer.projectId}
            onPick={(plan) => {
              setAnchorEl(null);
              alertOffer.onPick(plan);
            }}
          />
        )}
        <MenuItem
          onClick={() => {
            setMethodAnchor(anchorEl);
            setAnchorEl(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:info-circle-linear" width={16} />
          </ListItemIcon>
          {METHOD_TITLE}
        </MenuItem>
      </Menu>
      <MethodPopover
        anchorEl={methodAnchor}
        onClose={() => setMethodAnchor(null)}
      />
    </>
  );
}

PageMenu.propTypes = {
  onAddMarker: PropTypes.func.isRequired,
  alertOffer: PropTypes.shape({
    candidate: PropTypes.object.isRequired,
    projectId: PropTypes.string.isRequired,
    onPick: PropTypes.func.isRequired,
  }),
};

// Copies the question, the headline with how sure, and the link: three
// lines with no session text.
function ShareButton({ explanation, link }) {
  const share = async () => {
    const copied = await copyToClipboard(shareText(explanation, link));
    enqueueSnackbar(copied ? "Summary copied" : "Could not copy the summary", {
      variant: copied ? "success" : "error",
    });
  };
  return (
    <Tooltip title="Copy a summary and link">
      <IconButton size="small" aria-label="Share" onClick={share}>
        <Iconify icon="solar:share-linear" />
      </IconButton>
    </Tooltip>
  );
}

ShareButton.propTypes = {
  explanation: PropTypes.object.isRequired,
  link: PropTypes.string.isRequired,
};

function Loading({ label }) {
  return <ContentSkeleton variant="page" label={label} />;
}

Loading.propTypes = { label: PropTypes.string.isRequired };

function NothingToExplain() {
  return (
    <EmptyState
      icon="solar:chart-2-linear"
      title="Nothing to explain"
      description="This explanation saved no numbers."
    />
  );
}

// An explanation the read could not find here, with the way to the
// project's Reports.
function NotInProject({ observeId, projectName }) {
  return (
    <Box
      data-testid="why-not-found"
      sx={{
        borderWidth: 1,
        borderStyle: "dashed",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <EmptyState
        variant="no-results"
        icon="solar:document-text-linear"
        title={`This explanation is not in ${projectName || "this project"}`}
        action={
          <Button
            component={RouterLink}
            to={paths.dashboard.insightsHub.whyList(observeId)}
            variant="outlined"
            color="inherit"
            size="small"
          >
            Open changes
          </Button>
        }
      />
    </Box>
  );
}

NotInProject.propTypes = {
  observeId: PropTypes.string,
  projectName: PropTypes.string,
};

// Only an administrator can lift a licence refusal, in the License settings.
// A hosted organization has no such page (the message names the plan), so
// the page offers it only on a self-hosted install.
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

const FILTER_ICON = "solar:filter-linear";
// The same words as the Why link's tooltip on a filtered view.
const UNFILTERED_TIP = "Uses all sessions. Your filter is not applied.";

// The scope's chips: one per filter the explanation was asked inside, or
// what the measure counts (scopeText); with filters on where the page was
// opened from but none on the explanation, an "Unfiltered" chip says so.
// Filter keys and values are the project's own text; a long one is cut
// short, and its tooltip shows it whole.
function scopeItems(explanation, filtered) {
  const filters = scopeFilters(explanation);
  if (filters.length > 0) {
    return filters.map((filter, index) => ({
      key: `filter-${index}`,
      tip: filterText(filter),
      text: filterText(filter),
      icon: FILTER_ICON,
      projectText: true,
      focusable: true,
    }));
  }
  const whole = { key: "scope", tip: "Scope", text: scopeText(explanation) };
  if (!filtered) return [whole];
  return [
    whole,
    {
      key: "unfiltered",
      tip: UNFILTERED_TIP,
      text: "Unfiltered",
      icon: FILTER_ICON,
      focusable: true,
    },
  ];
}

// "Nov 18–Dec 1" from the explanation's window, or "". The window's end
// is exclusive, so its last day is the day of the moment before it.
function windowText(request) {
  const end = timeOf(request?.window?.end);
  return dayRange(
    timeOf(request?.window?.start),
    end === null ? null : end - 1,
  );
}

// What the measure counts. An Ask answer's share counts only the rows its
// run answered, which can be a filtered or sampled part of the project.
function scopeText(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "topic_measure")
    return metric.run_id
      ? "Topic · report sample"
      : explanation?.request?.scope?.filter_count
        ? `Live topic · ${explanation.request.scope.filter_count} active filter${explanation.request.scope.filter_count === 1 ? "" : "s"}`
        : "Live topic";
  return metric?.type === ASK_ANSWER
    ? "Ask run's answered rows"
    : "Whole project";
}

// The Measure control; scope; the days before and after the change (or the
// whole window when nothing moved), read-only on a saved explanation; what
// a comparison around a release was read against, and the Compare control;
// then, as small text on the right, when its numbers are from and whether
// the change has recovered since.
function ScopeRow({ explanation, projectId, onAddMarker, filtered = false }) {
  const windows = changeDayWindows(explanation);
  const days = windows
    ? [
        {
          key: "before",
          tip: "The days before it moved",
          text: `Before ${windows.before}`,
        },
        {
          key: "after",
          tip: `Changed ${windows.from}`,
          text: `After ${windows.after}`,
        },
      ]
    : [
        {
          key: "window",
          tip: "Window",
          text: windowText(explanation?.request),
        },
      ];
  const items = [
    ...scopeItems(explanation, filtered),
    ...days,
    {
      key: "baseline",
      tip: "What the change was read against",
      text: baselineWord(explanation),
    },
  ].filter((item) => item.text);
  const notes = snapshotNotes(explanation);
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ mb: 3 }}
    >
      {/* Measure, then the chips, then Compare; the two menus share one
          start at a time. */}
      <ScopeMenus
        explanation={explanation}
        projectId={projectId}
        onAddMarker={onAddMarker}
      >
        {items.map((item) => (
          // describeChild keeps the chip's text as its name.
          <Tooltip key={item.key} title={item.tip} describeChild>
            <Chip
              size="medium"
              variant="outlined"
              label={item.text}
              icon={
                item.icon ? <Iconify icon={item.icon} width={14} /> : undefined
              }
              tabIndex={0}
              sx={{
                maxWidth: item.projectText ? "min(240px, 100%)" : "100%",
                color: "text.secondary",
              }}
              data-testid={`why-scope-${item.key}`}
            />
          </Tooltip>
        ))}
      </ScopeMenus>
      {notes.length > 0 && (
        <Stack
          direction="row"
          flexWrap="wrap"
          gap={1}
          sx={{ ml: { sm: "auto" } }}
        >
          {notes.map((note) => (
            <Tooltip key={note.key} title={note.tip}>
              <Typography
                variant="s3"
                tabIndex={0}
                data-testid={`why-scope-${note.key}`}
                sx={{ color: "text.tertiary" }}
              >
                {note.text}
              </Typography>
            </Tooltip>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

ScopeRow.propTypes = {
  explanation: PropTypes.object.isRequired,
  /** The project Measure and Compare start their explanations in. */
  projectId: PropTypes.string,
  onAddMarker: PropTypes.func,
  /** The page was opened from a view with filters on. */
  filtered: PropTypes.bool,
};

// The change once, as numbers: "61% ↓31 points". Colour on the change only.
// Hovering or focusing it shows the level before and after, and the days
// either side.
function DeltaBadge({ explanation, worse }) {
  const result = explanation?.result ?? null;
  const change = changeOf(result);
  if (!change) return null;
  const unit = unitOf(result);
  return (
    <Tooltip title={deltaTip(explanation)} describeChild>
      <Stack
        direction="row"
        alignItems="baseline"
        gap={0.75}
        tabIndex={0}
        data-testid="why-delta"
      >
        <Typography
          variant="s1"
          sx={{ fontVariantNumeric: "tabular-nums", fontWeight: 600 }}
        >
          {/* The after level as the title and the hover write it. */}
          {formatPair(change.before, change.after, unit)[1]}
        </Typography>
        <WhyDelta
          worse={worse}
          change={`${change.delta < 0 ? "↓" : "↑"}${formatAmount(change.delta, unit)}`}
        />
      </Stack>
    </Tooltip>
  );
}

DeltaBadge.propTypes = {
  explanation: PropTypes.object,
  worse: PropTypes.bool,
};

// What caused how much: the waterfall, a row per measured part, then the
// changes checked and ruled out. Nothing shows when the run measured no
// part and ruled nothing out.
function CausedSection({
  result,
  request,
  sources,
  worse,
  label = "",
  lowerWorse = null,
  onOpenLead,
}) {
  const model = useMemo(() => waterfallModel(result), [result]);
  const rows = causeRows(result, model, request, label);
  const ruled = ruledOutRows(result, sources);
  if (!model && !ruled.length) return null;
  return (
    <Section
      component="section"
      aria-label="What caused how much"
      title="What caused how much"
      sx={{ mt: 3 }}
    >
      {model && (
        <Waterfall model={model} worse={worse} onOpenLead={onOpenLead} />
      )}
      <CauseRows
        rows={rows}
        unit={model?.unit}
        digits={model?.partDecimals}
        delta={model?.delta}
        worse={worse}
      />
      <RuledOut
        rows={ruled}
        unit={unitOf(result)}
        lowerWorse={lowerWorse}
        result={result}
      />
    </Section>
  );
}

CausedSection.propTypes = {
  result: PropTypes.object,
  /** The explanation's request: the dose charts read its bucket and window. */
  request: PropTypes.object,
  sources: PropTypes.array.isRequired,
  worse: PropTypes.bool,
  /** The number explained, named in a model change's table. */
  label: PropTypes.string,
  /** Which side of the measure is worse, for the grid's tint. */
  lowerWorse: PropTypes.bool,
  onOpenLead: PropTypes.func,
};

// Read refusals a cached answer gives way to: no licence, no access, or not
// found.
const REFUSED_READS = new Set([402, 403, 404]);

const hasContent = (result) =>
  Boolean(
    result &&
      ((Array.isArray(result.series?.points) &&
        result.series.points.length > 0) ||
        (Array.isArray(result.sources) && result.sources.length > 0) ||
        result.verdict?.headline),
  );

// The explanation's own project, when it names one.
const projectOf = (explanation) => {
  const id = explanation?.project_id;
  return id === undefined || id === null || id === "" ? null : String(id);
};

export default function WhyPage() {
  const { observeId, explanationId } = useParams();
  const location = useLocation();
  // The screen that opened the page, for the first crumb.
  const from =
    location.state?.from === "observe-graph" &&
    location.state?.sourceProjectId !== observeId
      ? null
      : location.state?.from;
  // The hub page above holds the project it checked.
  const workspace = useOutletContext();
  const [searchParams] = useSearchParams();
  const requested = searchParams.get("state");
  const preview = PREVIEWS.includes(requested) ? requested : null;
  const flag = useWhyExplainerFlag();
  const { isCloud } = useDeploymentMode();
  const { currentWorkspaceId } = useWorkspace();
  // Creating an alert takes the same role as adding one in Alerts.
  const canAlert = useCanStartRuns();
  const licenseAction = isCloud ? undefined : <LicenseSettings />;
  const query = useWhyExplanation(explanationId, {
    enabled: flag.enabled && !preview,
  });
  // A read refused for the licence, for access or as not found stands over
  // an answer read before: the page shows the refusal instead, and its title
  // no longer asks that answer's question.
  const refused = query.isError && REFUSED_READS.has(errorStatus(query.error));
  const explanation = query.data ?? null;
  const result = explanation?.result ?? null;
  const sources = useMemo(() => stripSources(result), [result]);
  const worse = changeIsWorse(explanation?.request, changeOf(result)?.delta);
  const completed =
    !refused && explanation?.status === "completed" && hasContent(result);
  // A link that names another project than the explanation's: the page
  // moves to the explanation's own project rather than show it under this
  // one's picker.
  const ownProject = projectOf(explanation);
  const elsewhere = Boolean(
    ownProject &&
      observeId &&
      ownProject.toLowerCase() !== String(observeId).toLowerCase(),
  );
  const projectId = ownProject ?? observeId ?? null;
  // The project's releases in the explanation's window, drawn on its chart.
  const releases = useReleaseMarkers(projectId, explanation?.request?.window, {
    enabled: completed && !preview && !elsewhere,
  });
  // The open popover and drawer belong to the project and explanation they
  // were opened on; moving to another one closes them.
  const shown = `${observeId ?? ""}:${explanationId ?? ""}`;
  const [chipState, setChip] = useState(null);
  const chip = chipState?.shown === shown ? chipState : null;
  // The popover shows the open chip's lane as the snapshot on screen has it,
  // so a refetch updates it. A chip opened on a change needs that change to
  // be in the snapshot still, as an event of the chip's lane.
  let selectedSource = null;
  if (chip) {
    const sameChange = (laneSource) =>
      laneSource.lane === chip.lane && laneSource.eventId === chip.eventId;
    const stillThere =
      !chip.eventId || eventById(result, chip.eventId)?.kind === chip.lane;
    if (stillThere) selectedSource = sources.find(sameChange) ?? null;
  }
  // A chip whose lane or change the snapshot no longer has closes.
  const chipOrphaned = Boolean(chip) && !selectedSource;
  useEffect(() => {
    if (chipOrphaned) setChip(null);
  }, [chipOrphaned]);
  // Where the "Add a release marker" drawer was opened from: "chip", "menu",
  // "action" or null while it is closed.
  const [selection, setSelection] = useState(null);
  const transition = selection?.id === explanationId ? selection.index : 0;
  const selectTransition = (index) =>
    setSelection({ id: explanationId, index });
  const [openMarker, setOpenMarker] = useState(null);
  const markerFrom = openMarker?.shown === shown ? openMarker.from : null;
  const setMarkerFrom = useCallback(
    (from) => setOpenMarker(from ? { from, shown } : null),
    [shown],
  );
  // The alert drawer's `{ shown, plan, open }`: the explanation it was opened
  // on, the alert the menu confirmed, and whether it is still open; or null.
  const [openAlert, setOpenAlert] = useState(null);
  const alertShown = openAlert?.shown === shown ? openAlert : null;
  // The explanation whose change was marked as expected on this page; the
  // read's `marked_expected` covers a mark made before the page opened.
  const [markedHere, setMarkedHere] = useState(null);
  const marked = explanation?.marked_expected === true || markedHere === shown;
  // Closed for good once the page moves on, so coming back does not reopen
  // them.
  useEffect(() => {
    setChip(null);
    setOpenMarker(null);
    setOpenAlert(null);
  }, [shown]);

  // One view per explanation, once its answer shows. Ids and fixed words
  // only: no question, headline, label or lane text leaves the page.
  const viewedRef = useRef(null);
  useEffect(() => {
    if (!completed || preview || elsewhere) return;
    if (viewedRef.current === explanationId) return;
    viewedRef.current = explanationId;
    trackEvent(Events.whyExplainerViewed, {
      project_id: projectId,
      explanation_id: explanationId ?? null,
      verdict_kind: result?.verdict?.kind ?? null,
      family: result?.family ?? null,
      confidence: shownConfidence(result, sources),
    });
  }, [
    completed,
    preview,
    elsewhere,
    explanationId,
    projectId,
    result,
    sources,
  ]);

  const openChip = useCallback(
    (source, anchorEl) => {
      // The Agent lane with no releases yet opens the way to send them.
      if (source.lane === "agent" && source.state === STATE.NOT_CONNECTED) {
        setMarkerFrom("chip");
      } else {
        setChip({
          shown,
          lane: source.lane,
          eventId: source.eventId,
          anchorEl,
        });
      }
      trackEvent(Events.whyChipOpened, {
        project_id: projectId,
        explanation_id: explanationId ?? null,
        source: source.lane,
        state: source.state,
      });
    },
    [projectId, explanationId, shown, setMarkerFrom],
  );
  // An open lead under the waterfall opens that lane's chip popover.
  const openLead = useCallback(
    (lane, anchorEl) => {
      const source = sources.find((item) => item.lane === lane);
      if (source) openChip(source, anchorEl);
    },
    [sources, openChip],
  );

  if (!flag.ready) return <Loading label="Loading" />;
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;

  const frame = (content, badge = null, actions = null) => (
    <Frame
      observeId={observeId}
      from={typeof from === "string" ? from : undefined}
      title={shortQuestionOf(refused ? null : explanation)}
      fullTitle={questionOf(refused ? null : explanation)}
      badge={badge}
      actions={actions}
    >
      {content}
    </Frame>
  );
  const retry = () => query.refetch();
  const notInProject = () => {
    const name = workspace?.project?.name;
    return frame(
      <NotInProject
        observeId={observeId}
        projectName={typeof name === "string" ? name : undefined}
      />,
    );
  };

  if (preview === "loading") {
    return frame(<Loading label="Loading the explanation" />);
  }
  if (preview === "error") {
    return frame(
      <ErrorState title="Could not load this explanation" onRetry={retry} />,
    );
  }
  if (preview === "empty") return frame(<NothingToExplain />);
  if (preview === "notfound") return notInProject();

  // A failed read, also one while the run was still working: polling stops
  // on an error, so the page offers a retry instead of a loader that waits.
  // A refusal shows even with an answer read before.
  const stillWorking = OPEN_STATUSES.includes(explanation?.status);
  if (query.isError && (refused || !explanation || stillWorking)) {
    const status = errorStatus(query.error);
    if (status === 402) {
      return frame(<ErrorState title={NOT_LICENSED} action={licenseAction} />);
    }
    if (status === 404 || status === 403) return notInProject();
    return frame(
      <ErrorState
        title="Could not load this explanation"
        onRetry={isFinalError(status) ? undefined : retry}
      />,
    );
  }
  if (!explanation) {
    // A read that answered with nothing has nothing to wait for.
    return frame(
      query.isPending ? (
        <Loading label="Loading the explanation" />
      ) : (
        <NothingToExplain />
      ),
    );
  }
  if (elsewhere) {
    // The page it moves to keeps the way back.
    return (
      <Navigate
        to={paths.dashboard.insightsHub.why(ownProject, explanationId)}
        state={location.state}
        replace
      />
    );
  }
  if (stillWorking) {
    const { step, steps } = explanation.progress ?? {};
    return frame(
      <Loading
        label={
          step && steps
            ? `Working out why it changed, step ${step} of ${steps}`
            : "Working out why it changed"
        }
      />,
    );
  }
  if (explanation.status === "failed") {
    // "license": only an administrator can fix it, so no retry.
    const license = explanation.error_code === "license";
    return frame(
      <ErrorState
        title="Could not explain this change"
        detail={explanation.error || undefined}
        action={license ? licenseAction : undefined}
      />,
    );
  }
  if (!completed) return frame(<NothingToExplain />);

  const addMarker = () => setMarkerFrom("menu");
  const action = primaryAction(result, {
    worse: actionWorse(explanation.request, changeOf(result)?.delta),
  });
  // Ids and fixed words only, as for the view.
  const actionClicked = (id) =>
    trackEvent(Events.whyActionClicked, {
      project_id: projectId,
      explanation_id: explanationId ?? null,
      action: id,
      verdict_kind: result?.verdict?.kind ?? null,
    });
  const pagePath = paths.dashboard.insightsHub.why(projectId, explanationId);
  const link = `${globalThis.location?.origin ?? ""}${pagePath}`;
  // The alert the verdict may offer, for those who can add alerts. The menu
  // offers it once Alerts' list of the project's evals confirms it.
  const candidateAlert = canAlert && projectId ? alertPlan(explanation) : null;
  const alertMenu = candidateAlert && {
    candidate: candidateAlert,
    projectId,
    onPick: (plan) => {
      actionClicked(`alert_${plan.kind}`);
      setOpenAlert({ shown, plan, open: true });
    },
  };
  // The page offers the mark, and the chart notes a saved one, only for a
  // change in the eval itself or a change for the better.
  const markable = canMarkExpected(result, worse);
  const split = result?.change_journey?.transitions?.some(
    (step) => step?.before && step?.after,
  );
  return frame(
    <>
      <ScopeRow
        explanation={explanation}
        filtered={openedFiltered(location.state)}
        projectId={projectId ?? undefined}
        onAddMarker={addMarker}
      />
      {/* Keep the chart visible while switching between the regression
          and recovery. Narrow windows retain the same reading order. */}
      <Box
        sx={
          split
            ? {
                "@container (min-width: 1540px)": {
                  display: "grid",
                  gridTemplateColumns: "minmax(0,1.25fr) minmax(0,1fr)",
                  gridTemplateRows: "auto 1fr",
                  columnGap: 3,
                  alignItems: "start",
                  "& > .transition-details": {
                    gridColumn: 2,
                    gridRow: "1 / span 2",
                    minWidth: 0,
                    borderLeft: 1,
                    borderColor: "divider",
                    pl: 3,
                    alignSelf: "stretch",
                    "& > section": { pt: 0 },
                  },
                  "& > section": { gridColumn: 1, minWidth: 0 },
                  "& > section:first-of-type": { borderBottom: 0, pb: 1 },
                },
              }
            : undefined
        }
      >
        <Hero
          key={`answer-${explanationId}`}
          onTransition={selectTransition}
          transition={transition}
          explanation={explanation}
          sources={sources}
          worse={worse}
          marked={markable && marked}
          openLane={
            selectedSource?.lane ?? (markerFrom === "chip" ? "agent" : null)
          }
          onOpenChip={openChip}
          releases={releases}
        />
        <Box className="transition-details">
          <ChangeJourney
            key={`journey-${explanationId}`}
            explanation={explanation}
            transition={transition}
            onTransition={selectTransition}
          />
        </Box>
        <TopicEvidence explanation={explanation} />
      </Box>
      <BehaviourSection
        // Folded or open as each explanation starts, not as the last was left.
        key={explanationId}
        result={result}
        explanation={explanation}
        worse={worse}
        projectId={projectId}
      />
      <ChipPopover
        anchorEl={selectedSource ? chip.anchorEl : null}
        source={selectedSource}
        explanation={explanation}
        onClose={() => setChip(null)}
      />
      <CausedSection
        result={result}
        request={explanation.request}
        sources={sources}
        worse={worse}
        label={metricLabel(explanation)}
        lowerWorse={lowerIsWorse(explanation.request)}
        onOpenLead={openLead}
      />
      <WhereItDropped
        // A split picked on one explanation does not carry to the next.
        key={explanationId}
        model={whereModel(result)}
        explanation={explanation}
        // Only the explanation's own project, never the link's: a live split
        // is read where the saved one was.
        projectId={ownProject ?? undefined}
      />
      {explanation.request?.metric?.type !== "topic_measure" && (
        <AskAboutChange explanation={explanation} projectId={projectId} />
      )}
      <ReleaseMarkerDrawer
        open={markerFrom !== null}
        onClose={() => setMarkerFrom(null)}
        projectId={projectId}
        workspaceId={currentWorkspaceId ?? undefined}
      />
      {/* Closing keeps the plan, so the drawer slides shut with it. */}
      <AlertDrawer
        open={Boolean(alertShown?.open && candidateAlert)}
        plan={alertShown?.plan ?? null}
        projectId={projectId ?? undefined}
        onClose={() =>
          setOpenAlert((current) => current && { ...current, open: false })
        }
      />
    </>,
    <DeltaBadge explanation={explanation} worse={worse} />,
    <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
      <VerdictAction
        action={
          action?.id === ACTION.ADD_MARKER && explanation.change_context?.length
            ? null
            : action
        }
        onAddMarker={() => setMarkerFrom("action")}
        onClicked={actionClicked}
      />
      {markable && (
        <MarkExpectedButton
          key={shown}
          explanationId={String(explanationId)}
          marked={marked}
          onMarked={() => {
            setMarkedHere(shown);
            // So the saved read says marked when the page comes back to it.
            query.refetch();
          }}
        />
      )}
      <ShareButton explanation={explanation} link={link} />
      {/* A fresh menu per explanation, so its popover does not carry over. */}
      <PageMenu key={shown} onAddMarker={addMarker} alertOffer={alertMenu} />
    </Stack>,
  );
}
