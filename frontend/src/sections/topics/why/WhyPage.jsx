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
  Breadcrumbs,
  Button,
  Chip,
  IconButton,
  Link,
  ListItemIcon,
  Menu,
  MenuItem,
  Skeleton,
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
import { FAB_CLEARANCE_PB } from "src/sections/common/ux/useFabGutter";
import { SIMULATOR_SOURCE } from "src/sections/insights-hub/insightsHubLinks";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { Events, trackEvent } from "src/utils/Mixpanel";
import {
  actionErrorMessage,
  errorStatus,
} from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import AlertDrawer from "./AlertDrawer";
import AskAboutChange from "./AskAboutChange";
import BehaviourSection from "./BehaviourSection";
import CauseRows from "./CauseRows";
import ChangeJourney from "./ChangeJourney";
import ChipPopover from "./ChipPopover";
import EvalChange from "./EvalChange";
import EvalsMissed from "./EvalsMissed";
import { evalsMissedParams } from "./evalsMissed";
import ScopeMenus, { FixedControl } from "./ScopeMenus";
import TopicEvidence from "./TopicEvidence";
import Hero from "./Hero";
import MarkExpectedButton from "./MarkExpectedButton";
import MethodPopover, { METHOD_TITLE } from "./MethodPopover";
import ReleaseMarkerDrawer from "./ReleaseMarkerDrawer";
import { RescoreDialog } from "./Rescore";
import RestorePromptDrawer from "./RestorePromptDrawer";
import { useCanEditPrompts } from "./restorePlan";
import RevertEvalDialog from "./RevertEvalDialog";
import RuledOut from "./RuledOut";
import SaveExplanationButton from "./SaveExplanationButton";
import VerdictAction from "./VerdictAction";
import { rollbackReleaseAction } from "./releaseRollback";
import { replayAction } from "./whyReplay";
import Waterfall, { waterfallCaption } from "./Waterfall";
import WhereItDropped from "./WhereItDropped";
import WhyDelta from "./WhyDelta";
import { modelSwitches, useModelSwitches, withSwitches } from "./modelSwitches";
import { markersInWindow, useReleaseMarkers } from "./releaseMarkers";
import {
  MONITOR_TYPE,
  alertOnOffer,
  alertPlan,
  useAlertEvals,
} from "./whyAlerts";
import { unfilteredChipTip } from "./whyEntry";
import { CHANGES_TITLE } from "./whatChanged";
import { useWhyExplainerFlag } from "./whyExplainerFlag";
import { rescoreOffer, rescoreToggle, withOriginalScores } from "./whyRescore";
import { shareText, subjectHint } from "./whyList";
import { topicScopeText, useLensName } from "./whyTopics";
import {
  ACTION,
  ASK_ANSWER,
  COMPARE_VIEW_PARAM,
  ALL_TOPICS,
  LANE_ICON,
  OPEN_STATUSES,
  STATE,
  actionWorse,
  isAllTopicsMetric,
  isScopedRequest,
  baselineWord,
  canMarkExpected,
  expectedChange,
  expectedReach,
  causeRows,
  changeIsWorse,
  chanceChangeOf,
  changeOf,
  untestedChange,
  compareGroups,
  deltaChip,
  deltaTip,
  asksAboutChange,
  eventById,
  filterText,
  formatPair,
  gridMeasure,
  guardNextVersion,
  guardOffer,
  guardSaved,
  isFinalError,
  lowerIsWorse,
  metricLabel,
  openedFiltered,
  primaryAction,
  questionOf,
  revertEvalOffer,
  ruledOutRows,
  scopeFilters,
  shortQuestionOf,
  shownConfidence,
  shownPreviousDays,
  snapshotNotes,
  stripSources,
  unitOf,
  useWhyExplanation,
  waterfallModel,
  whereModel,
  wholePoints,
} from "./whyApi";

// /dashboard/insights/:observeId/reports/why/:explanationId: one saved
// change explanation. The Topics workspace checks the project and
// holds the page's title, so the question here is a section heading.
// From the top: the breadcrumb, the question with the change as numbers,
// one toolbar row (Measure, Scope, Compare, then Share and Save), and the
// answer with its action. Under the answer: what caused how much, where it
// dropped, what the agent does differently, and the row to ask about the
// change.
//
// ?state=loading|error|empty|notfound previews those states; any other
// value is ignored.

const PREVIEWS = ["loading", "error", "empty", "notfound"];

const NOT_LICENSED = "Insights is not in your organization's plan or license";

// The ⋯ menu's way to record a change the lanes can't see.
const MARK_CHANGE = "Mark a change";

const isText = (value) => typeof value === "string" && value.trim() !== "";

const isTopic = (explanation) =>
  explanation?.request?.metric?.type === "topic_measure";

// Where the page was opened from, as the link that opened it says
// (location.state.from).
const FROM_CHANGES = "weekly-changes";

// The first crumb: the screen that opened the page, and the way back to it.
// With no known origin it is Insights, the tab the page sits under. Opened
// from Ask, it goes back to the Ask page that opened it when the link names
// one of this project's (location.state.back), else to the Ask tab. It
// never depends on the explanation, so it does not change once that is
// read.
function rootCrumb(from, observeId, back = null) {
  if (from === FROM_CHANGES) {
    return {
      key: "changes",
      label: CHANGES_TITLE,
      to: paths.dashboard.insightsHub.whyList(observeId),
    };
  }
  if (from === "observe-graph") {
    return {
      key: "observe",
      label: "Observe",
      to: paths.dashboard.observe,
      back: true,
    };
  }
  if (from === "topics") {
    return {
      key: "topics",
      label: "Topics",
      to: paths.dashboard.insightsHub.overview(observeId),
    };
  }
  if (from === "ask") {
    const askTab = paths.dashboard.insightsHub.tab(observeId, "ask");
    // A run is the tab with ?run=<task>, or a page below the tab.
    const ownAsk =
      isText(back) &&
      (back === askTab ||
        back.startsWith(`${askTab}/`) ||
        back.startsWith(`${askTab}?`));
    return { key: "ask", label: "Ask", to: ownAsk ? back : askTab };
  }
  return {
    key: "reports",
    label: "Insights",
    to: paths.dashboard.insightsHub.tab(observeId, "reports"),
  };
}

const changesCrumb = (observeId) => ({
  key: "subject",
  label: CHANGES_TITLE,
  to: paths.dashboard.insightsHub.whyList(observeId),
});

// The lens's crumb, under Topics: its name and the overview on that lens,
// or a placeholder while the project's Topics settings are read. Null when
// nothing names the lens.
function lensCrumb(lensId, lensName, projectId) {
  if (lensName.pending) {
    return { key: "lens", label: "", loading: true, testId: "lens-loading" };
  }
  if (!isText(lensName.name)) return null;
  const query = new URLSearchParams({ lens: lensId });
  return {
    key: "lens",
    label: lensName.name,
    to: `${paths.dashboard.insightsHub.overview(projectId)}?${query}`,
  };
}

// The crumbs after the first: what the explanation is about. A topic's
// explanation names the topic and opens its page as "Inside this topic"
// does: on the saved run it was read from, or live over the same measure
// and days (one no longer in the project has no page, and is named alone);
// under Topics its lens comes first, as on the topic's own page.
// Any other one names its number when opened from the project's changes,
// and else goes to them.
function subjectCrumbs(explanation, observeId, { root, lens = null }) {
  if (isTopic(explanation)) {
    const metric = explanation.request.metric;
    const projectId = explanation.project_id ?? observeId;
    const named = isText(metric.lens) && isText(metric.topic_id);
    const topicPath =
      projectId && named && !explanation.topic_gone
        ? paths.dashboard.insightsHub.topic(
            projectId,
            metric.lens,
            metric.topic_id,
          )
        : null;
    const { start, end } = explanation.request.window ?? {};
    const query = isText(metric.run_id)
      ? { run: metric.run_id }
      : {
          source: "live",
          ...(isText(metric.id) ? { measure: metric.id } : {}),
          ...(isText(start) ? { start } : {}),
          ...(isText(end) ? { end } : {}),
        };
    // All topics names no topic: its crumb opens the lens on Topics.
    const every = isAllTopicsMetric(metric) && projectId;
    const topic = every
      ? {
          key: "subject",
          label: ALL_TOPICS,
          to: `${paths.dashboard.insightsHub.overview(projectId)}?${new URLSearchParams({ lens: metric.lens })}`,
        }
      : {
          key: "subject",
          label: isText(metric.name) ? metric.name : "Topic",
          to: topicPath && `${topicPath}?${new URLSearchParams(query)}`,
        };
    return root.key === "topics" && lens ? [lens, topic] : [topic];
  }
  if (root.key === "changes") {
    // Its number, as the card that opened it names it.
    const label = subjectHint(explanation)?.name;
    return label ? [{ key: "subject", label }] : [];
  }
  return [changesCrumb(observeId)];
}

// While the explanation is read: only what the link that opened the page
// said it is about (`subject`, `{ topic, name, lens }`), else a
// placeholder. The page never guesses.
function hintCrumbs(subject, observeId, { root, lens = null }) {
  if (!subject) return [{ key: "subject", label: "", loading: true }];
  const named = { key: "subject", label: subject.name };
  if (subject.topic) {
    return root.key === "topics" && lens ? [lens, named] : [named];
  }
  if (root.key === "changes") return [named];
  return [changesCrumb(observeId)];
}

// location.state.subject when it names something, else null.
function subjectOf(locationState) {
  const subject = locationState?.subject;
  if (!subject || typeof subject !== "object" || !isText(subject.name)) {
    return null;
  }
  return {
    topic: subject.topic === true,
    name: subject.name,
    lens: isText(subject.lens) ? subject.lens : null,
  };
}

function Crumb({ crumb }) {
  const navigate = useNavigate();
  if (crumb.loading) {
    return (
      <Skeleton
        variant="text"
        width={120}
        data-testid={`why-crumb-${crumb.testId ?? "loading"}`}
        sx={{ typography: "s1" }}
      />
    );
  }
  if (!crumb.to) {
    return (
      <Typography variant="s1" sx={{ color: "text.secondary" }}>
        {crumb.label}
      </Typography>
    );
  }
  return (
    <Link
      component={RouterLink}
      to={crumb.to}
      // Back to Observe goes back in history, so its filters and range
      // come back as they were; a click that opens a new tab keeps the link.
      onClick={
        crumb.back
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
      // A crumb that goes back in history says so; its name still starts
      // from the word it shows.
      aria-label={crumb.back ? `Back to ${crumb.label}` : undefined}
      variant="s1"
      underline="hover"
      color="text.secondary"
    >
      {crumb.label}
    </Link>
  );
}

Crumb.propTypes = {
  crumb: PropTypes.shape({
    label: PropTypes.string.isRequired,
    to: PropTypes.string,
    back: PropTypes.bool,
    /** Not known yet: a placeholder. */
    loading: PropTypes.bool,
    testId: PropTypes.string,
  }).isRequired,
};

// The crumbs: the first, then what the page is about. `lens` is the lens's
// crumb, which a topic's explanation opened from Topics has.
function Crumbs({ root, crumbsAfter, lens = null }) {
  const rest = crumbsAfter(lens);
  return (
    <Breadcrumbs
      aria-label="Breadcrumb"
      separator="/"
      sx={{
        typography: "s1",
        color: "text.disabled",
        "& .MuiBreadcrumbs-separator": { mx: 0.75 },
      }}
    >
      <Crumb crumb={root} />
      {rest.map((crumb) => (
        <Crumb key={crumb.key} crumb={crumb} />
      ))}
    </Breadcrumbs>
  );
}

Crumbs.propTypes = {
  root: PropTypes.object.isRequired,
  /** The crumbs after the first, given the lens's crumb or null. */
  crumbsAfter: PropTypes.func.isRequired,
  lens: PropTypes.object,
};

// The same crumbs with the lens's own, whose name the project's Topics
// settings give: read only for a topic's explanation opened from Topics.
function LensCrumbs({ projectId, lensId, ...rest }) {
  const lensName = useLensName(projectId, lensId);
  return <Crumbs {...rest} lens={lensCrumb(lensId, lensName, projectId)} />;
}

LensCrumbs.propTypes = {
  projectId: PropTypes.string,
  lensId: PropTypes.string.isRequired,
};

function Frame({
  observeId,
  from,
  back = null,
  explanation = null,
  subject = null,
  title,
  fullTitle,
  badge,
  loading = false,
  children,
}) {
  const root = rootCrumb(from, observeId, back);
  const projectId = explanation?.project_id ?? observeId;
  // Under Topics, a topic's crumb follows its lens's, as on its own page.
  const lensId = loading
    ? subject?.topic && subject.lens
    : isTopic(explanation) && explanation.request.metric.lens;
  const showsLens = root.key === "topics" && isText(lensId);
  // While the explanation is read, only what the link that opened the page
  // knows: a placeholder for the rest, and for the question.
  const crumbsAfter = (lens) =>
    loading
      ? hintCrumbs(subject, observeId, { root, lens })
      : subjectCrumbs(explanation, observeId, { root, lens });
  return (
    <Box
      sx={{
        px: { xs: 2, md: 3 },
        pt: 2,
        pb: FAB_CLEARANCE_PB,
        maxWidth: 2400,
        mx: "auto",
        containerType: "inline-size",
      }}
    >
      {showsLens ? (
        <LensCrumbs
          projectId={projectId ? String(projectId) : undefined}
          lensId={lensId}
          root={root}
          crumbsAfter={crumbsAfter}
        />
      ) : (
        <Crumbs root={root} crumbsAfter={crumbsAfter} />
      )}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{ mt: 1, mb: 1.5, minWidth: 0 }}
      >
        {loading ? (
          <Skeleton
            variant="text"
            width={320}
            data-testid="why-title-loading"
            sx={{ typography: "m1" }}
          />
        ) : (
          <Typography
            variant="m1"
            component="h2"
            aria-label={fullTitle}
            title={fullTitle}
            sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
        )}
        {badge}
      </Stack>
      {children}
    </Box>
  );
}

Frame.propTypes = {
  observeId: PropTypes.string,
  /**
   * location.state.from: "weekly-changes", "topics", "ask" or
   * "observe-graph" names the first crumb; any other origin starts at the
   * hub.
   */
  from: PropTypes.string,
  /**
   * location.state.back: the Ask page that opened it, which its "Ask"
   * crumb goes back to when it is one of this project's.
   */
  back: PropTypes.string,
  /** The explanation on the page, for the crumbs after the first. */
  explanation: PropTypes.object,
  /**
   * location.state.subject, `{ topic, name, lens }`: what the link that
   * opened the page says it is about, named while it loads.
   */
  subject: PropTypes.shape({
    topic: PropTypes.bool,
    name: PropTypes.string,
    lens: PropTypes.string,
  }),
  title: PropTypes.node.isRequired,
  fullTitle: PropTypes.string.isRequired,
  badge: PropTypes.node,
  /** The explanation is still being read: a placeholder for the question. */
  loading: PropTypes.bool,
  children: PropTypes.node,
};

// The menu's item for an alert the verdict offers.
function AlertItem({ plan, onPick, ...other }) {
  return (
    <MenuItem {...other} onClick={() => onPick(plan)}>
      <ListItemIcon>
        <Iconify icon="solar:bell-linear" width={14} />
      </ListItemIcon>
      {plan.label}
    </MenuItem>
  );
}

AlertItem.propTypes = {
  plan: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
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
  return <AlertItem plan={plan} onPick={onPick} {...other} />;
}

AlertMenuItem.propTypes = {
  /** alertPlan(explanation), before the eval list confirms it. */
  candidate: PropTypes.object.isRequired,
  projectId: PropTypes.string.isRequired,
  onPick: PropTypes.func.isRequired,
};

// The page's icon buttons (Share, ⋯) carry a hairline border, so they read
// as buttons beside the outlined toolbar controls. The theme sets the rest.
const OUTLINED_ICON = { border: "1px solid", borderColor: "divider" };

// The page's ⋯ menu, and the method popover it opens. `alertOffer` is the
// alert the verdict may offer (`{ candidate, projectId, onPick }`), or null.
// `promptLink` is the cause's template in Prompts while Restore is the
// primary action, which then takes the place of "Open prompt". `onRevert`
// opens the confirmation to revert the eval that changed, when it can.
// `guard` saves the failing runs of the change that leads for the next
// version's tests (`{ label, tip, busy, onPick }`), where the server can.
// "Mark a change" is always here, as in the design, never the primary.
function PageMenu({
  onAddMarker,
  alertOffer = null,
  promptLink = null,
  onRevert = null,
  revertLabel = "Revert eval",
  guard = null,
  rescore = null,
}) {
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
        sx={OUTLINED_ICON}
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
        {promptLink && (
          <MenuItem
            component={RouterLink}
            to={promptLink}
            onClick={() => setAnchorEl(null)}
          >
            <ListItemIcon>
              <Iconify icon={LANE_ICON.prompt} width={14} />
            </ListItemIcon>
            Open in Prompts
          </MenuItem>
        )}
        {onRevert && (
          <MenuItem
            onClick={() => {
              setAnchorEl(null);
              onRevert();
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:restart-linear" width={14} />
            </ListItemIcon>
            {revertLabel}
          </MenuItem>
        )}
        {rescore && (
          <MenuItem
            // Once a re-score finished the item toggles it, checked while
            // the re-scored ruler is drawn.
            {...(typeof rescore.checked === "boolean" && {
              role: "menuitemcheckbox",
              "aria-checked": rescore.checked,
            })}
            onClick={() => {
              setAnchorEl(null);
              rescore.onPick();
            }}
          >
            <ListItemIcon>
              <Iconify
                icon={
                  rescore.checked
                    ? "solar:check-circle-linear"
                    : "solar:checklist-linear"
                }
                width={14}
              />
            </ListItemIcon>
            {rescore.label}
          </MenuItem>
        )}
        {guard && (
          <MenuItem
            disabled={guard.busy}
            title={guard.tip}
            onClick={() => {
              setAnchorEl(null);
              guard.onPick();
            }}
          >
            <ListItemIcon>
              <Iconify icon="solar:shield-check-linear" width={14} />
            </ListItemIcon>
            {guard.label}
          </MenuItem>
        )}
        <MenuItem
          onClick={() => {
            setAnchorEl(null);
            onAddMarker();
          }}
        >
          <ListItemIcon>
            <Iconify icon={LANE_ICON.agent} width={14} />
          </ListItemIcon>
          {MARK_CHANGE}
        </MenuItem>
        {/* After an item that always shows, which takes the menu's focus.
            Only an eval's alert waits for the eval list; a topic's alert
            (Topics' own) and a cost alert need none. */}
        {alertOffer &&
          (alertOffer.candidate.monitor?.type !== MONITOR_TYPE.EVAL ? (
            <AlertItem
              plan={alertOffer.candidate}
              onPick={(plan) => {
                setAnchorEl(null);
                alertOffer.onPick(plan);
              }}
            />
          ) : (
            <AlertMenuItem
              candidate={alertOffer.candidate}
              projectId={alertOffer.projectId}
              onPick={(plan) => {
                setAnchorEl(null);
                alertOffer.onPick(plan);
              }}
            />
          ))}
        <MenuItem
          onClick={() => {
            setMethodAnchor(anchorEl);
            setAnchorEl(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:info-circle-linear" width={14} />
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
  promptLink: PropTypes.string,
  onRevert: PropTypes.func,
  /** The revert's words: "Revert to v3", or "Revert eval". */
  revertLabel: PropTypes.string,
  guard: PropTypes.shape({
    label: PropTypes.string.isRequired,
    tip: PropTypes.string,
    busy: PropTypes.bool,
    onPick: PropTypes.func.isRequired,
  }),
  /** "Re-score with v4": `{ label, onPick }`, for the eval's own change. */
  rescore: PropTypes.shape({
    label: PropTypes.string.isRequired,
    onPick: PropTypes.func.isRequired,
    /** Once a re-score finished: whether its ruler is drawn. */
    checked: PropTypes.bool,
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
      <IconButton
        size="small"
        aria-label="Share"
        onClick={share}
        sx={OUTLINED_ICON}
      >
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

// The not-found panel's second line, as the design words it.
const NOT_IN_PROJECT_LINE =
  "It may belong to another project, or the sample data no longer has it.";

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
        description={NOT_IN_PROJECT_LINE}
        action={
          <Button
            component={RouterLink}
            to={paths.dashboard.insightsHub.whyList(observeId)}
            variant="outlined"
            color="inherit"
            size="small"
          >
            See what changed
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

// What a comparison's groups count: a topic's own unit ("sessions",
// "traces"), else the traces the whole project's comparison reads.
function countedNoun(explanation) {
  if (!isTopic(explanation)) return "traces";
  const unit = explanation?.request?.metric?.unit;
  return typeof unit === "string" && unit.trim() ? unit.trim() : "sessions";
}

// A topic's explanation keeps only how many Topics filters it was asked
// inside, never their values. The Topics page that started it hands their
// words over (location.state.filterWords), so the person who set them sees
// each named; anyone else sees how many there were.
function topicFilterItems(explanation, filterWords) {
  const count = Number(explanation?.request?.scope?.filter_count) || 0;
  if (count <= 0) return [];
  const words = Array.isArray(filterWords)
    ? filterWords.filter((word) => typeof word === "string" && word.trim())
    : [];
  if (words.length === count) {
    return words.map((word, index) => ({
      key: `filter-${index}`,
      tip: `${word.trim()} · only these sessions are counted`,
      text: word.trim(),
      icon: FILTER_ICON,
      projectText: true,
      focusable: true,
    }));
  }
  return [
    {
      key: "filter-0",
      tip: "Only the sessions inside the Topics filters it was asked with are counted.",
      text: `${count} Topics filter${count === 1 ? "" : "s"}`,
      icon: FILTER_ICON,
      focusable: true,
    },
  ];
}

// The scope's chips: one per filter the explanation was asked inside, or
// what the measure counts (scopeText); with filters on where the page was
// opened from but none on the explanation, an "Unfiltered" chip says so.
// Filter keys and values are the project's own text; a long one is cut
// short, and its tooltip shows it whole.
function scopeItems(
  explanation,
  filtered,
  filterWords = null,
  openedWords = null,
) {
  const topicFilters = topicFilterItems(explanation, filterWords);
  if (topicFilters.length > 0) return topicFilters;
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
      tip: unfilteredChipTip(openedWords),
      text: "Unfiltered",
      icon: FILTER_ICON,
      focusable: true,
    },
  ];
}

// What the measure counts. An Ask answer's share counts only the rows its
// run answered, which can be a filtered or sampled part of the project.
function scopeText(explanation) {
  const metric = explanation?.request?.metric ?? explanation?.metric;
  if (metric?.type === "topic_measure") return topicScopeText(explanation);
  return metric?.type === ASK_ANSWER
    ? "Ask run's answered rows"
    : "Whole project";
}

// One toolbar row: Measure, Scope and Compare (with any filter the
// explanation was asked inside, and "Unfiltered" when the page was opened
// from a filtered view), what a comparison around a release was read
// against; then on the right, as small text, when its numbers are from and
// whether the change has recovered since, Share and Save. The days before
// and after the change sit in Compare's tooltip. A topic's Measure, Scope
// and Compare are its own menus, or set values while Topics is off; a
// whole-project Scope is set.
function ScopeRow({
  explanation,
  projectId,
  onAddMarker,
  filtered = false,
  filterWords = null,
  openedWords = null,
  link,
  onSaved,
}) {
  const topic = isTopic(explanation);
  const all = scopeItems(explanation, filtered, filterWords, openedWords);
  // A topic's Scope is its own control.
  const items = all.filter((item) => !(topic && item.key === "scope"));
  const baseline = baselineWord(explanation);
  const notes = snapshotNotes(explanation);
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      sx={{ mb: 3 }}
    >
      {/* Measure, then the scope, then Compare; the menus share one start
          at a time. */}
      <ScopeMenus
        explanation={explanation}
        projectId={projectId}
        onAddMarker={onAddMarker}
      >
        {items.map((item) =>
          item.key === "scope" ? (
            <FixedControl
              key={item.key}
              label="Scope"
              value={item.text}
              tip="What the number counts"
              testId="why-scope-scope"
            />
          ) : (
            // describeChild keeps the chip's text as its name.
            <Tooltip key={item.key} title={item.tip} describeChild>
              <Chip
                size="medium"
                variant="outlined"
                label={item.text}
                icon={
                  item.icon ? (
                    <Iconify icon={item.icon} width={13} />
                  ) : undefined
                }
                tabIndex={0}
                sx={{
                  maxWidth: item.projectText ? "min(240px, 100%)" : "100%",
                  color: "text.secondary",
                }}
                data-testid={`why-scope-${item.key}`}
              />
            </Tooltip>
          ),
        )}
      </ScopeMenus>
      {baseline && (
        <Tooltip title="What the change was read against" describeChild>
          <Chip
            size="medium"
            variant="outlined"
            label={baseline}
            tabIndex={0}
            sx={{ maxWidth: "100%", color: "text.secondary" }}
            data-testid="why-scope-baseline"
          />
        </Tooltip>
      )}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={1}
        sx={{ ml: "auto" }}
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
        <ShareButton explanation={explanation} link={link} />
        {explanation.status === "completed" && (
          // A fresh button per explanation, so a save made on the one left,
          // or still answering, does not carry over to the next.
          <SaveExplanationButton
            key={`save-${explanation.id ?? ""}`}
            explanation={explanation}
            projectId={projectId}
            onChanged={onSaved}
          />
        )}
      </Stack>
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
  /** The Topics filters this explanation was started with, in words. */
  filterWords: PropTypes.arrayOf(PropTypes.string),
  /** The Topics filters on where the page was opened from, in words. */
  openedWords: PropTypes.arrayOf(PropTypes.string),
  /** The page's own link, which Share copies. */
  link: PropTypes.string.isRequired,
  /** Called once Save keeps it in the project's changes, or stops. */
  onSaved: PropTypes.func,
};

// The change once, as numbers: "61% ↓31 points". Colour on the change only.
// Hovering or focusing it shows the level before and after, and the days
// either side. Two stretches whose gap is no real change keep their numbers,
// in grey.
function DeltaBadge({ explanation, worse }) {
  const [params] = useSearchParams();
  const result = explanation?.result ?? null;
  const chance = chanceChangeOf(result);
  const found = changeOf(result) ?? chance;
  if (!found) return null;
  const unit = unitOf(result);
  // Compare's "Previous 7 days" reads the numbers over the last 7 days
  // against the 7 before them; the answer below still starts from the day
  // the change started.
  const lastWeek = shownPreviousDays(
    explanation,
    params.get(COMPARE_VIEW_PARAM),
  );
  const change = lastWeek ?? found;
  const tip = lastWeek
    ? [
        formatPair(lastWeek.before, lastWeek.after, unit).join(" → "),
        `Before ${lastWeek.windows.before}`,
        `After ${lastWeek.windows.after}`,
      ].join(" · ")
    : deltaTip(explanation);
  const tone = lastWeek
    ? changeIsWorse(explanation?.request, lastWeek.delta)
    : worse;
  return (
    <Tooltip title={tip} describeChild>
      <Stack
        direction="row"
        alignItems="baseline"
        gap={0.75}
        tabIndex={0}
        data-testid="why-delta"
      >
        <Typography
          variant="s1"
          sx={{
            fontVariantNumeric: "tabular-nums",
            fontWeight: 600,
            ...(chance && { color: "text.secondary" }),
          }}
        >
          {/* The after level as the title and the hover write it. */}
          {formatPair(change.before, change.after, unit)[1]}
        </Typography>
        {/* A rate's points as its levels write them, so "61%" reads "↓31"
            beside "92%" on the title, the waterfall and "overall". */}
        <WhyDelta
          worse={tone}
          change={deltaChip(
            wholePoints(change.before, change.after, unit) ?? change.delta,
            unit,
          )}
        />
      </Stack>
    </Tooltip>
  );
}

DeltaBadge.propTypes = {
  explanation: PropTypes.object,
  worse: PropTypes.bool,
};

const CAUSED_TITLE = "What caused how much";

// What caused how much: the waterfall, a row per measured part, then the
// changes checked and ruled out. Nothing shows when the run measured no
// part and ruled nothing out. The title's tooltip says what the waterfall
// shows.
function CausedSection({
  result,
  explanation,
  sources,
  worse,
  label = "",
  lowerWorse = null,
  onOpenLead,
  onOpenRow,
  focus = null,
}) {
  const model = useMemo(() => waterfallModel(result), [result]);
  const rows = causeRows(
    result,
    model,
    explanation?.request,
    label,
    explanation?.prompt_restore,
  );
  const ruled = ruledOutRows(result, sources);
  if (!model && !ruled.length) return null;
  const caption = waterfallCaption(model);
  return (
    <Section
      component="section"
      aria-label={CAUSED_TITLE}
      title={
        caption ? (
          <Tooltip title={caption} describeChild>
            <Box component="span" tabIndex={0} data-testid="why-caused-title">
              {CAUSED_TITLE}
            </Box>
          </Tooltip>
        ) : (
          CAUSED_TITLE
        )
      }
      sx={{ mt: 3 }}
    >
      {model && (
        <Waterfall
          model={model}
          worse={worse}
          onOpenLead={onOpenLead}
          onOpenRow={onOpenRow}
          explanation={explanation}
        />
      )}
      <CauseRows
        rows={rows}
        unit={model?.unit}
        digits={model?.partDecimals}
        delta={model?.delta}
        worse={worse}
        focus={focus}
        noun={countedNoun(explanation)}
        projectId={explanation?.project_id ?? null}
      />
      <RuledOut
        rows={ruled}
        unit={unitOf(result)}
        lowerWorse={lowerWorse}
        result={result}
        focus={focus}
        measure={gridMeasure(explanation)}
        noun={countedNoun(explanation)}
      />
      {/* A topic's cause its eval did not notice: read only for one. */}
      {evalsMissedParams(explanation) && (
        <EvalsMissed explanation={explanation} />
      )}
    </Section>
  );
}

CausedSection.propTypes = {
  result: PropTypes.object,
  /**
   * The saved explanation: the dose charts read its request's bucket and
   * window, and the waterfall the days either side of the change.
   */
  explanation: PropTypes.object,
  sources: PropTypes.array.isRequired,
  worse: PropTypes.bool,
  /** The number explained, named in a model change's table. */
  label: PropTypes.string,
  /** Which side of the measure is worse, for the grid's tint. */
  lowerWorse: PropTypes.bool,
  onOpenLead: PropTypes.func,
  /** (eventId) when a waterfall bar is clicked: open that change's row. */
  onOpenRow: PropTypes.func,
  /** `{ eventId, n }`: the change a strip chip jumped to. */
  focus: PropTypes.object,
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

// Whether a pointer event landed on `element`'s box.
function pointIsOn(element, event) {
  const box = element?.getBoundingClientRect?.();
  if (!box || typeof event?.clientX !== "number") return false;
  return (
    event.clientX >= box.left &&
    event.clientX <= box.right &&
    event.clientY >= box.top &&
    event.clientY <= box.bottom
  );
}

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
  // Restore changes Prompts, so it takes the role Prompts asks for.
  const canEditPrompts = useCanEditPrompts();
  const licenseAction = isCloud ? undefined : <LicenseSettings />;
  const query = useWhyExplanation(explanationId, {
    enabled: flag.enabled && !preview,
  });
  // A read refused for the licence, for access or as not found stands over
  // an answer read before: the page shows the refusal instead, and its title
  // no longer asks that answer's question.
  const refused = query.isError && REFUSED_READS.has(errorStatus(query.error));
  // The explanation the original scores are shown on (its finished re-score
  // toggled off from the ⋯ menu), or null: its new version's ruler is then
  // drawn faint again. Moving to another explanation shows its re-score.
  const [original, setOriginal] = useState(null);
  const shownKey = `${observeId ?? ""}:${explanationId ?? ""}`;
  const loaded = query.data ?? null;
  const showsOriginal = original === shownKey && rescoreToggle(loaded) !== null;
  // One object per read and toggle, so nothing keyed on it reruns each render.
  const explanation = useMemo(
    () => (showsOriginal ? withOriginalScores(loaded) : loaded),
    [showsOriginal, loaded],
  );
  const result = explanation?.result ?? null;
  const sources = useMemo(() => stripSources(result), [result]);
  const worse = changeIsWorse(explanation?.request, changeOf(result)?.delta);
  // The colour of the change: none where nothing tested it.
  const tone = untestedChange(result) ? null : worse;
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
  // The project's releases in the explanation's window, drawn on its chart,
  // and the model switches in it: those the run saved, and those of the last
  // two weeks for one saved before a switch was named.
  const drawsMarks = completed && !preview && !elsewhere;
  const askedDays = explanation?.request?.window;
  const recorded = useReleaseMarkers(projectId, askedDays, {
    enabled: drawsMarks,
  });
  const recentSwitches = useModelSwitches(
    drawsMarks ? projectId : null,
    askedDays,
  );
  const releases = useMemo(
    () =>
      withSwitches(recorded, [
        ...markersInWindow(modelSwitches(result?.events), askedDays),
        ...recentSwitches,
      ]),
    [recorded, recentSwitches, result, askedDays],
  );
  // The open popover and drawer belong to the project and explanation they
  // were opened on; moving to another one closes them.
  const shown = shownKey;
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
  // The explanation Restore's drawer was opened on, or null while closed.
  const [openRestore, setOpenRestore] = useState(null);
  const restoreOpen = openRestore === shown;
  // The explanation the eval's revert was opened on, or null while closed.
  const [openRevert, setOpenRevert] = useState(null);
  // The explanation the eval's re-score was opened on, or null while closed.
  const [openRescore, setOpenRescore] = useState(null);
  // Saving the failing runs for the next version's tests, one at a time.
  const [guarding, setGuarding] = useState(false);
  const navigate = useNavigate();
  // The change a strip chip was last double-clicked on, `{ shown, eventId,
  // n }`: its row under the waterfall opens and scrolls into view.
  const [leadFocus, setLeadFocus] = useState(null);
  const focusLead = useCallback(
    (source) => {
      setChip(null);
      setLeadFocus((last) => ({
        shown,
        eventId: source.eventId,
        n: (last?.n ?? 0) + 1,
      }));
    },
    [shown],
  );
  // Closed for good once the page moves on, so coming back does not reopen
  // them.
  useEffect(() => {
    setChip(null);
    setOpenMarker(null);
    setOpenAlert(null);
    setOpenRestore(null);
    setOpenRevert(null);
    setLeadFocus(null);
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

  const frame = (content, badge = null, loading = false) => (
    <Frame
      observeId={observeId}
      from={typeof from === "string" ? from : undefined}
      back={
        typeof location.state?.back === "string"
          ? location.state.back
          : undefined
      }
      explanation={refused ? null : explanation}
      subject={subjectOf(location.state)}
      title={shortQuestionOf(refused ? null : explanation)}
      fullTitle={questionOf(refused ? null : explanation)}
      badge={badge}
      loading={loading}
    >
      {content}
    </Frame>
  );

  // The crumbs already say where the page was opened from.
  if (!flag.ready) return frame(<Loading label="Loading" />, null, true);
  // The flag turned out off while the route was still registered.
  if (!flag.enabled) return <Navigate to="/404" replace />;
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
    return frame(<Loading label="Loading the explanation" />, null, true);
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
    // A read that answered with nothing has nothing to wait for. While it is
    // read, the page names neither a question nor what it is about.
    if (query.isPending) {
      return frame(<Loading label="Loading the explanation" />, null, true);
    }
    return frame(<NothingToExplain />);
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
  // The server's plan to restore the version before a prompt cause, for
  // those who can change Prompts; otherwise the prompt opens in Prompts.
  const restorePlan = canEditPrompts ? explanation.prompt_restore : null;
  const actionIsWorse = actionWorse(
    explanation.request,
    changeOf(result)?.delta,
  );
  // Rolling back an agent release, or the replay that splits changes that
  // landed together, where the verdict has no other action. A replay would
  // spend credits, so it takes the role starting a run does.
  const action =
    primaryAction(result, {
      worse: actionIsWorse,
      restore: restorePlan,
      scoped: isScopedRequest(explanation.request),
    }) ??
    rollbackReleaseAction(result, { worse: actionIsWorse }) ??
    (canAlert ? replayAction(result) : null);
  const restoring = action?.id === ACTION.RESTORE_PROMPT ? action : null;
  // While Restore is the primary action, the ⋯ menu still opens the prompt.
  const promptLink = restoring
    ? `${paths.dashboard.workbench}/create/${encodeURIComponent(restoring.plan.template_id)}`
    : null;
  const reread = () => query.refetch();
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
  // Reverting the eval that changed writes its pin, so it takes the role
  // adding an alert does.
  const revertOffer = canAlert ? revertEvalOffer(result) : null;
  // A re-score starts an Instant eval run, so it takes the same role. Once
  // one has finished, the item toggles the page between its re-scored and
  // its original scores instead, which anyone reading may do.
  const toggle = rescoreToggle(loaded, showsOriginal);
  const rescoreItem = !toggle && canAlert ? rescoreOffer(explanation) : null;
  let rescoreMenu = null;
  if (toggle) {
    rescoreMenu = {
      label: toggle.label,
      checked: toggle.checked,
      onPick: () => {
        actionClicked(showsOriginal ? "rescore_shown" : "rescore_original");
        setOriginal(showsOriginal ? null : shown);
        enqueueSnackbar(toggle.toast, { variant: "info" });
      },
    };
  } else if (rescoreItem) {
    rescoreMenu = {
      label: rescoreItem.label,
      onPick: () => {
        actionClicked("rescore");
        setOpenRescore(shown);
      },
    };
  }
  // Guarding writes a dataset, so it takes the same role.
  const guardItem = canAlert ? guardOffer(explanation) : null;
  const runGuard = async () => {
    if (guarding) return;
    actionClicked("guard");
    setGuarding(true);
    try {
      const { message, link } = guardSaved(
        await guardNextVersion(String(explanationId)),
      );
      enqueueSnackbar(message, {
        variant: "success",
        ...(link && {
          action: () => (
            <Button
              color="inherit"
              size="small"
              onClick={() => navigate(link.to)}
            >
              {link.label}
            </Button>
          ),
        }),
      });
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: "Couldn't save the failing conversations.",
        }),
        { variant: "error" },
      );
    } finally {
      setGuarding(false);
    }
  };
  const guardMenu = guardItem
    ? { ...guardItem, busy: guarding, onPick: runGuard }
    : null;
  // The page offers the mark, and the chart notes a saved one, only for a
  // change in the eval itself or a change for the better.
  const markable = canMarkExpected(result, worse);
  const split = result?.change_journey?.transitions?.some(
    (step) => step?.before && step?.after,
  );
  // The answer's own actions, on the headline's row: the one primary
  // button, Mark as expected where it applies, and the ⋯ menu.
  const heroActions = (
    <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
      <VerdictAction
        action={
          action?.id === ACTION.ADD_MARKER && explanation.change_context?.length
            ? null
            : action
        }
        onAddMarker={() => setMarkerFrom("action")}
        onRestore={() => setOpenRestore(shown)}
        onClicked={actionClicked}
        projectId={projectId ?? undefined}
        explanation={explanation}
        onReplayStarted={reread}
      />
      {markable && (
        <MarkExpectedButton
          key={`mark-${shown}`}
          explanationId={String(explanationId)}
          marked={marked}
          measure={metricLabel(explanation)}
          change={expectedChange(result)?.label ?? ""}
          reach={expectedReach(explanation)}
          onMarked={() => {
            setMarkedHere(shown);
            // So the saved read says marked when the page comes back to it.
            query.refetch();
          }}
        />
      )}
      {/* A fresh menu per explanation, so its popover does not carry over. */}
      <PageMenu
        key={`menu-${shown}`}
        onAddMarker={addMarker}
        alertOffer={alertMenu}
        promptLink={promptLink}
        onRevert={
          revertOffer
            ? () => {
                actionClicked("revert_eval");
                setOpenRevert(shown);
              }
            : null
        }
        revertLabel={revertOffer?.action}
        guard={guardMenu}
        rescore={rescoreMenu}
      />
    </Stack>
  );
  // Sections in the order they answer: the answer, what caused how much,
  // where it dropped, inside the topic, what the agent does differently,
  // then the row to ask about the change.
  return frame(
    <>
      <ScopeRow
        explanation={explanation}
        filtered={openedFiltered(location.state)}
        filterWords={
          location.state?.scopeId === explanation.id
            ? location.state?.filterWords
            : null
        }
        openedWords={location.state?.filterWords ?? null}
        projectId={projectId ?? undefined}
        onAddMarker={addMarker}
        link={link}
        onSaved={reread}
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
          tone={tone}
          // A change marked as expected says so on the chart, whatever the
          // page offers now.
          marked={marked}
          openLane={
            selectedSource?.lane ?? (markerFrom === "chip" ? "agent" : null)
          }
          onOpenChip={openChip}
          onFocusLead={focusLead}
          releases={releases}
          // The project's changes of the last two weeks: "All changes (N)"
          // lists the same changes What changed counts.
          changesOf={elsewhere ? null : projectId}
          actions={heroActions}
          voice={workspace?.project?.source === SIMULATOR_SOURCE}
        />
        <Box className="transition-details">
          <ChangeJourney
            key={`journey-${explanationId}`}
            explanation={explanation}
            transition={transition}
            onTransition={selectTransition}
          />
        </Box>
      </Box>
      <ChipPopover
        anchorEl={selectedSource ? chip.anchorEl : null}
        source={selectedSource}
        explanation={explanation}
        voice={workspace?.project?.source === SIMULATOR_SOURCE}
        onClose={(event, reason) => {
          // A double click on the chip: the popover its first click opened
          // takes the second, on its backdrop over the chip.
          if (
            reason === "backdropClick" &&
            event?.detail >= 2 &&
            selectedSource?.eventId &&
            pointIsOn(chip?.anchorEl, event)
          ) {
            focusLead(selectedSource);
            return;
          }
          setChip(null);
        }}
        onShowRow={focusLead}
      />
      <CausedSection
        result={result}
        explanation={explanation}
        sources={sources}
        worse={tone}
        label={metricLabel(explanation)}
        lowerWorse={lowerIsWorse(explanation.request)}
        onOpenLead={openLead}
        onOpenRow={(eventId) => focusLead({ eventId })}
        focus={leadFocus?.shown === shown ? leadFocus : null}
      />
      <EvalChange explanation={explanation} />
      <WhereItDropped
        // A split picked on one explanation does not carry to the next. No
        // sibling shares its key, so the last explanation's section goes.
        key={`where-${explanationId}`}
        // A group comparison's split is one group against the other, not a
        // drop over time; its waterfall shows it instead.
        model={compareGroups(explanation) ? null : whereModel(result)}
        explanation={explanation}
        // Only the explanation's own project, never the link's: a live split
        // is read where the saved one was.
        projectId={ownProject ?? undefined}
      />
      <TopicEvidence explanation={explanation} />
      <BehaviourSection
        // Folded or open as each explanation starts, not as the last was left.
        key={`behaviour-${explanationId}`}
        result={result}
        explanation={explanation}
        worse={worse}
        projectId={projectId}
      />
      {/* Not for a report sample's topic or a topic inside filters. */}
      {asksAboutChange(explanation) && (
        <AskAboutChange explanation={explanation} projectId={projectId} />
      )}
      <ReleaseMarkerDrawer
        open={markerFrom !== null}
        onClose={() => setMarkerFrom(null)}
        projectId={projectId}
        workspaceId={currentWorkspaceId ?? undefined}
        showCi={markerFrom === "chip"}
        projectName={
          typeof workspace?.project?.name === "string"
            ? workspace.project.name
            : undefined
        }
        voice={workspace?.project?.source === SIMULATOR_SOURCE}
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
      {rescoreItem && (
        <RescoreDialog
          key={`rescore-${shown}`}
          open={openRescore === shown}
          explanationId={String(explanationId)}
          label={rescoreItem.label}
          onClose={() => setOpenRescore(null)}
          onStarted={reread}
        />
      )}
      {revertOffer && (
        <RevertEvalDialog
          key={`revert-${shown}`}
          open={openRevert === shown}
          offer={revertOffer}
          explanationId={String(explanationId)}
          onClose={() => setOpenRevert(null)}
          onReverted={reread}
        />
      )}
      {restoring && (
        <RestorePromptDrawer
          key={`restore-${shown}`}
          open={restoreOpen}
          onClose={() => setOpenRestore(null)}
          plan={restoring.plan}
          explanation={explanation}
          projectId={projectId ?? undefined}
          onRestored={reread}
        />
      )}
    </>,
    <DeltaBadge explanation={explanation} worse={tone} />,
  );
}
