import React, {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import {
  Autocomplete,
  Box,
  ButtonBase,
  IconButton,
  TextField,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { enqueueSnackbar } from "notistack";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import PageHeader from "src/components/page-header";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { paths } from "src/routes/paths";
import { useChangeCount } from "src/sections/topics/why/useChangeCount";
import { useWhyExplainerFlag } from "src/sections/topics/why/whyExplainerFlag";
import Iconify from "src/components/iconify";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "src/utils/insights-telemetry";
import InsightsReplayScope from "src/components/insights-replay-scope";
import {
  FalconIcon,
  useOpenFalconAI,
} from "src/sections/falcon-ai/components/FalconAIFab";
import HubAutoRefresh from "./HubAutoRefresh";
import HubFirstVisitStrip from "./HubFirstVisitStrip";
import HubFitCost from "./HubFitCost";
import HubTopicsHow from "./HubTopicsHow";
import useHubShortcuts from "./useHubShortcuts";
import { InsightsHubContext } from "./hubContext";
import {
  HUB_TABS,
  hubPath,
  projectKindLabel,
  topicsTabSearch,
} from "./insightsHubLinks";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";

// The Insights hub's chrome: title, project picker, tab row, then the tab.
// With Topics on, a first visit also gets a compact strip above the tab row.
// No toolbar row: each tab brings its own controls (Topics its lens switch,
// Ask and Reports their scope).

const TAB_META = {
  [HUB_TABS.TOPICS]: {
    label: "Topics",
    icon: "solar:widget-4-linear",
    feature: CAPABILITY.INSIGHTS,
  },
  [HUB_TABS.ASK]: {
    label: "Ask",
    icon: "mdi:creation-outline",
    feature: CAPABILITY.INSTANT_EVAL,
  },
  [HUB_TABS.REPORTS]: {
    label: "Reports",
    icon: "solar:stars-minimalistic-linear",
    feature: CAPABILITY.INSIGHTS,
  },
};

const HUB_INFO =
  "Ask answers one question for every row. Reports find patterns in a sample.";

// Each tab's question is its tooltip on the tab row. With Topics on, the ⓘ
// beside the title opens "How they fit together" instead of HUB_INFO: the
// project's tabs in order, each a link to it under its question, the
// hand-offs between them and, on a project's Topics tab, how Topics counts.
const TAB_QUESTION = {
  [HUB_TABS.TOPICS]: "What's happening?",
  [HUB_TABS.ASK]: "Is this happening?",
  [HUB_TABS.REPORTS]: "Why is it happening?",
};
const TAB_NOTE = {
  [HUB_TABS.TOPICS]: "Groups requests by intent",
  [HUB_TABS.ASK]: "Checked on every row",
  [HUB_TABS.REPORTS]: "A deep report on a sample",
};
// Each hand-off goes from one or more tabs to another. One shows where the
// project has its destination and at least one of its sources.
const HAND_OFFS = [
  { from: [HUB_TABS.TOPICS], to: HUB_TABS.ASK, label: "Check one thing" },
  { from: [HUB_TABS.TOPICS], to: HUB_TABS.REPORTS, label: "Explain a topic" },
  {
    from: [HUB_TABS.ASK, HUB_TABS.REPORTS],
    to: HUB_TABS.TOPICS,
    label: "Track as a topic",
  },
];
// The popover is wider where it also shows how Topics counts.
const FIT_WIDTH = 420;
const FIT_WIDTH_WITH_HOW = 640;

// The hand-offs a project's tabs allow, each from the tabs it has.
function handOffsFor(tabs) {
  return HAND_OFFS.flatMap(({ from, to, label }) => {
    const sources = from.filter((tab) => tabs.includes(tab));
    if (!tabs.includes(to) || sources.length === 0) return [];
    return [{ from: sources, to, label }];
  });
}

function FitTab({
  tab,
  projectId,
  isActive,
  locked = false,
  compact = false,
  onPick,
}) {
  const { label, icon } = TAB_META[tab];
  const { pathname, search, hash } = useLocation();
  const disabled = !projectId;
  // Compact is one line: the icon, then the question and the tab's name.
  // Either way its content starts at the left (and top), not the centre.
  const sx = {
    flex: 1,
    minWidth: 0,
    display: "flex",
    flexDirection: compact ? "row" : { xs: "row", sm: "column" },
    alignItems: compact ? "center" : "flex-start",
    justifyContent: "flex-start",
    gap: compact ? 1.25 : 1,
    ...(compact ? { py: 0.75, px: 1 } : { p: 1 }),
    borderRadius: 1,
    textAlign: "left",
    color: "text.primary",
    textDecoration: "none",
  };
  const focusRing = {
    outline: (t) => `2px solid ${t.palette.border.focus}`,
    outlineOffset: -2,
  };
  const body = (
    <>
      <Box
        sx={{
          width: 28,
          height: 28,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          color: disabled ? "text.disabled" : "text.primary",
          flexShrink: 0,
        }}
      >
        <Iconify icon={icon} width={16} />
      </Box>
      <Box
        sx={{
          minWidth: 0,
          ...(compact && {
            display: "flex",
            alignItems: "baseline",
            gap: 0.75,
            flexWrap: "wrap",
          }),
        }}
      >
        <Typography
          variant="s1"
          component="span"
          sx={{
            display: compact ? "inline" : "block",
            fontWeight: 600,
            color: disabled ? "text.disabled" : "text.primary",
          }}
        >
          {TAB_QUESTION[tab]}
        </Typography>
        <Typography
          variant="s3"
          component="span"
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            fontWeight: 500,
            color: "text.tertiary",
          }}
        >
          {label}
          {/* As on the tab row: the link still opens, onto the upgrade gate. */}
          {locked && <EnterpriseMark compact />}
        </Typography>
        {!compact && TAB_NOTE[tab] && (
          <Typography
            variant="s3"
            component="span"
            sx={{ display: "block", color: "text.tertiary" }}
          >
            {TAB_NOTE[tab]}
          </Typography>
        )}
      </Box>
    </>
  );
  const name = `${label}, ${TAB_QUESTION[tab]}${
    locked ? ", Enterprise feature" : ""
  }`;

  // The pick-a-project page has no project to open a tab for.
  if (disabled) {
    return (
      <CustomTooltip
        show
        describeChild
        title="Pick a project first"
        placement="bottom"
        arrow
        size="small"
        type="black"
      >
        <Box
          component="span"
          role="link"
          aria-label={name}
          aria-disabled="true"
          tabIndex={0}
          sx={{ ...sx, cursor: "not-allowed", "&:focus-visible": focusRing }}
        >
          {body}
        </Box>
      </CustomTooltip>
    );
  }
  return (
    <ButtonBase
      component={RouterLink}
      // The open tab's link is the page as it stands (its report or run), so
      // copying it or opening it in a new tab keeps them.
      to={isActive ? { pathname, search, hash } : hubPath(projectId, tab)}
      aria-label={name}
      aria-current={isActive ? "page" : undefined}
      onClick={(event) => {
        // Through the tab row's handler: it records the change and keeps the
        // open tab's URL. A modified click opens a new tab as a link does.
        if (
          event.metaKey ||
          event.ctrlKey ||
          event.shiftKey ||
          event.altKey ||
          event.button !== 0
        )
          return;
        event.preventDefault();
        onPick(tab);
      }}
      sx={{
        ...sx,
        bgcolor: isActive ? "background.paper" : "transparent",
        boxShadow: isActive
          ? (theme) => `0 0 0 1px ${theme.palette.divider}`
          : undefined,
        "&:hover": { bgcolor: isActive ? "action.selected" : "action.hover" },
        "&.Mui-focusVisible": focusRing,
      }}
    >
      {body}
    </ButtonBase>
  );
}

FitTab.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  projectId: PropTypes.string,
  isActive: PropTypes.bool.isRequired,
  locked: PropTypes.bool,
  compact: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
};

// The project's tabs in order, each a link under its question, then the
// hand-offs. `noHandOffs` is the compact form: question and name only.
export function HubFitColumns({
  projectId,
  activeTab,
  tabs,
  denied,
  onPick,
  noHandOffs = false,
}) {
  const handOffs = noHandOffs ? [] : handOffsFor(tabs);

  return (
    <>
      <Box
        sx={{
          display: "flex",
          alignItems: "stretch",
          // Compact on a narrow screen: one link per line, no arrows.
          flexDirection: { xs: "column", sm: "row" },
        }}
      >
        {tabs.map((tab, index) => (
          <React.Fragment key={tab}>
            {index > 0 && (
              <Box
                aria-hidden
                sx={{
                  display: { xs: "none", sm: "flex" },
                  alignItems: "center",
                  px: 0.5,
                  color: "text.disabled",
                }}
              >
                <Iconify icon="solar:arrow-right-linear" width={16} />
              </Box>
            )}
            <FitTab
              tab={tab}
              projectId={projectId}
              isActive={tab === activeTab}
              locked={Boolean(denied[TAB_META[tab].feature])}
              compact={noHandOffs}
              onPick={onPick}
            />
          </React.Fragment>
        ))}
      </Box>
      {handOffs.length > 0 && (
        <Box
          component="ul"
          aria-label="Hand-offs"
          sx={{
            listStyle: "none",
            m: 0,
            mt: 1,
            p: 0,
            px: 1,
            pt: 1,
            borderTop: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexWrap: "wrap",
            columnGap: 2,
            rowGap: 0.5,
          }}
        >
          {handOffs.map(({ from, to, label }) => (
            <Box
              component="li"
              key={`${from.join("-")}-${to}`}
              sx={{ display: "inline-flex", alignItems: "center", gap: 1 }}
            >
              <Typography
                variant="s3"
                component="span"
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 0.5,
                  fontWeight: 500,
                  color: "text.primary",
                }}
              >
                {from.map((tab) => TAB_META[tab].label).join(" / ")}
                <Iconify
                  icon="solar:arrow-right-linear"
                  width={12}
                  sx={{ color: "text.tertiary" }}
                />
                <Box component="span" sx={visuallyHidden}>
                  {" to "}
                </Box>
                {TAB_META[to].label}
              </Typography>
              <Box component="span" sx={visuallyHidden}>
                {": "}
              </Box>
              <Typography
                variant="s3"
                component="span"
                sx={{ color: "text.secondary" }}
              >
                {label}
              </Typography>
            </Box>
          ))}
        </Box>
      )}
    </>
  );
}

HubFitColumns.propTypes = {
  projectId: PropTypes.string,
  activeTab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  tabs: PropTypes.arrayOf(PropTypes.oneOf(Object.values(HUB_TABS))).isRequired,
  denied: PropTypes.objectOf(PropTypes.bool).isRequired,
  onPick: PropTypes.func.isRequired,
  noHandOffs: PropTypes.bool,
};

function HubFit({ projectId, activeTab, tabs, denied, onPick, buttonRef }) {
  const popover = usePopover();
  const titleId = useId();
  const dialogId = useId();
  const open = Boolean(popover.open);
  // On a project's Topics tab the popover also says how Topics counts.
  const withHow = activeTab === HUB_TABS.TOPICS && Boolean(projectId);
  const pick = (tab) => {
    popover.onClose();
    onPick(tab);
  };

  return (
    <>
      <IconButton
        ref={buttonRef}
        size="small"
        aria-label="How they fit together"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? dialogId : undefined}
        onClick={popover.onOpen}
        sx={{ p: 0.25, color: "text.disabled" }}
      >
        <Iconify icon="solar:info-circle-linear" width={14} />
      </IconButton>
      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-left"
        hiddenArrow
        sx={{
          p: 1.5,
          width: withHow ? FIT_WIDTH_WITH_HOW : FIT_WIDTH,
          maxWidth: "calc(100vw - 32px)",
        }}
        // The paper is what takes focus on open, so it is the named dialog.
        slotProps={{
          paper: {
            role: "dialog",
            id: dialogId,
            "aria-labelledby": titleId,
            "aria-modal": true,
          },
        }}
      >
        <Box>
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 1,
              mb: 1,
            }}
          >
            <Typography
              id={titleId}
              variant="m3"
              component="h2"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              How they fit together
            </Typography>
            <IconButton
              size="small"
              aria-label="Close"
              onClick={popover.onClose}
              sx={{ color: "text.disabled" }}
            >
              <Iconify icon="solar:close-linear" width={16} />
            </IconButton>
          </Box>
          <HubFitColumns
            projectId={projectId}
            activeTab={activeTab}
            tabs={tabs}
            denied={denied}
            onPick={pick}
          />
          {projectId && <HubFitCost projectId={projectId} tabs={tabs} />}
          {withHow && (
            <HubTopicsHow projectId={projectId} onClose={popover.onClose} />
          )}
        </Box>
      </CustomPopover>
    </>
  );
}

HubFit.propTypes = {
  projectId: PropTypes.string,
  activeTab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  tabs: PropTypes.arrayOf(PropTypes.oneOf(Object.values(HUB_TABS))).isRequired,
  denied: PropTypes.objectOf(PropTypes.bool).isRequired,
  onPick: PropTypes.func.isRequired,
  buttonRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
};

const SCOPE_GROUP = "Scope";
const PROJECTS_GROUP = "Projects";

// What a switch says: a project's data now fills the page; All projects
// works on Topics only, and a topic opened from it opens in its project.
const switchedText = (option) =>
  option.value
    ? `Switched to ${option.label}. Everything on this page now uses its data.`
    : "All projects works on Topics only. Opening a topic returns to its project.";

// Searchable: type part of a name to narrow the list. With Topics on, the
// menu has two groups: Scope, holding All projects (which only Topics
// reads), then Projects, each with its kind where the list says it.
function ProjectPicker({ projectId, onChange }) {
  const projects = useObserveProjectList();
  const topics = useTopicsTabEnabled();
  const options = useMemo(() => {
    const rows = projects.data ?? [];
    if (!topics) return rows;
    return [
      {
        value: null,
        label: "All projects",
        meta: "Topics only",
        group: SCOPE_GROUP,
      },
      ...rows.map((row) => ({
        ...row,
        meta: projectKindLabel(row.kind, row.source),
        group: PROJECTS_GROUP,
      })),
    ];
  }, [topics, projects.data]);
  // A project the list does not hold (still loading, or a bad link) shows
  // the placeholder instead of an out-of-range value.
  const value = options.find((o) => o.value === (projectId ?? null)) ?? null;
  // What is typed to search. Closing the list (Escape, a click away, a
  // pick) puts the picked project's name back, so a search left half-typed
  // never filters the list the next time it opens.
  const picked = value?.label ?? "";
  const [input, setInput] = useState(picked);
  useEffect(() => setInput(picked), [picked]);
  return (
    <Autocomplete
      size="small"
      options={options}
      value={value}
      inputValue={input}
      onInputChange={(_event, text) => setInput(text)}
      onClose={() => setInput(picked)}
      disableClearable
      autoHighlight
      disabled={projects.isLoading}
      isOptionEqualToValue={(option, selected) =>
        option.value === selected.value
      }
      getOptionLabel={(option) => option.label}
      groupBy={topics ? (option) => option.group : undefined}
      noOptionsText={
        projects.isError ? "Could not load projects" : "No matching project"
      }
      // Keyed by id: two projects may share a name.
      renderOption={({ key, ...props }, option) => (
        <li {...props} key={option.value ?? "all-projects"}>
          <Box
            component="span"
            sx={{
              display: "flex",
              alignItems: "baseline",
              gap: 1,
              width: "100%",
              minWidth: 0,
            }}
          >
            <Box
              component="span"
              sx={{
                flex: 1,
                minWidth: 0,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {option.label}
            </Box>
            {/* Not part of the option's name: assistive tech reads the
                project's name, as the picked value shows it. */}
            {option.meta && (
              <Box
                component="span"
                aria-hidden="true"
                sx={{
                  flexShrink: 0,
                  typography: "s3",
                  color: "text.tertiary",
                }}
              >
                {option.meta}
              </Box>
            )}
          </Box>
        </li>
      )}
      onChange={(_event, option) => {
        if (!option || option.value === (projectId ?? null)) return;
        enqueueSnackbar(switchedText(option), { variant: "info" });
        onChange(option.value);
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          placeholder="Select project"
          inputProps={{ ...params.inputProps, "aria-label": "Project" }}
        />
      )}
      sx={{
        width: { xs: "min(45vw, 200px)", sm: 200 },
        "& .MuiInputBase-root": { minHeight: 30 },
      }}
    />
  );
}

ProjectPicker.propTypes = {
  projectId: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

// The assistant's button in the tab row, on phones only: from sm up the
// floating assistant button (FalconAIFab) shows instead, and it is hidden
// below sm. Cmd+K opens the assistant everywhere.
function AssistantButton() {
  const openAssistant = useOpenFalconAI();
  return (
    <Box
      data-testid="hub-assistant-xs"
      sx={{ display: { xs: "inline-flex", sm: "none" }, flexShrink: 0 }}
    >
      <CustomTooltip title="Falcon AI (⌘K)" show placement="bottom" arrow>
        <IconButton
          aria-label="Ask Falcon AI"
          onClick={openAssistant}
          size="small"
          sx={{ flexShrink: 0, color: "text.secondary" }}
        >
          <FalconIcon sx={{ fontSize: 20 }} />
        </IconButton>
      </CustomTooltip>
    </Box>
  );
}

// Keep a stable header when the displayed report or question owns its scope.
// The live date and filter controls replace this slot once a Topics view mounts.
// Where the page owns its scope, the inert date control names no range: the
// page's own (a question's Past 30D, a report's week) is the one that counts,
// and a range named here could contradict it.
const TOPICS_DATE_LABEL = "Past 7D";
const OWN_SCOPE_DATE_LABEL = "Date range";

// The changes list (/reports/why) reads this week against last; an
// explanation below it (/reports/why/<id>) reads the change it explains.
const WHY_LIST_PATH = /\/reports\/why\/?$/;

function InactiveScope({ tab, projectId }) {
  const { pathname } = useLocation();
  const explaining = pathname.includes("/reports/why");
  const ownScope =
    Boolean(projectId) &&
    (explaining || tab === HUB_TABS.ASK || tab === HUB_TABS.REPORTS);
  const tip = !projectId
    ? "Pick a project first"
    : explaining
      ? WHY_LIST_PATH.test(pathname)
        ? "This week against last"
        : "Set by the change being explained"
      : tab === HUB_TABS.ASK
        ? "Set in the question’s scope"
        : tab === HUB_TABS.REPORTS
          ? "Set in the report’s data step"
          : "Set by this view";
  return (
    <CustomTooltip show describeChild title={tip} arrow placement="bottom">
      <Box component="span" tabIndex={0} sx={{ display: "flex", gap: 1 }}>
        {[
          [
            "solar:calendar-linear",
            ownScope ? OWN_SCOPE_DATE_LABEL : TOPICS_DATE_LABEL,
          ],
          ["solar:filter-linear", "Filter"],
        ].map(([icon, label]) => (
          <ButtonBase
            key={label}
            disabled
            aria-disabled="true"
            sx={{
              height: 28,
              px: 1,
              gap: 0.75,
              border: 1,
              borderRadius: "4px",
              borderColor: "divider",
              color: "text.tertiary",
              fontSize: 12,
              fontWeight: 500,
            }}
          >
            <Iconify icon={icon} width={14} sx={{ color: "text.disabled" }} />
            {label}
          </ButtonBase>
        ))}
      </Box>
    </CustomTooltip>
  );
}
InactiveScope.propTypes = {
  tab: PropTypes.string.isRequired,
  projectId: PropTypes.string,
};

// Keep the change link separate from Reports so each is independently
// focusable. It shows only with at least one change this week: nothing while
// the count loads, cannot be read, or is zero.
function ChangeBadge({ projectId }) {
  const { count } = useChangeCount(projectId);
  if (!(count > 0)) return null;
  const tip = `${count} ${count === 1 ? "change" : "changes"} this week`;
  return (
    <CustomTooltip show describeChild arrow title={tip} placement="bottom">
      <Box
        component={RouterLink}
        to={paths.dashboard.insightsHub.whyList(projectId)}
        aria-label="Project changes"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          height: 16,
          ml: -0.75,
          px: 0.75,
          borderRadius: "8px",
          flexShrink: 0,
          whiteSpace: "nowrap",
          fontSize: 11,
          fontWeight: 500,
          lineHeight: "16px",
          textDecoration: "none",
          // A pill at rest too: background.neutral barely shows on the page.
          bgcolor: "background.muted",
          color: "text.secondary",
          "&:hover": { color: "text.primary", bgcolor: "action.focus" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        {`${count} new`}
      </Box>
    </CustomTooltip>
  );
}
ChangeBadge.propTypes = { projectId: PropTypes.string.isRequired };

export default function HubFrame({
  projectId,
  projectSource,
  activeTab,
  tabs,
  trackView = true,
  firstVisitStrip = false,
  children,
}) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const fitButtonRef = useRef(null);
  const scrollRef = useRef(null);
  // 1, 2, 3, T and A, as on the Observe tab bar.
  useHubShortcuts({ projectId, source: projectSource, tabs });

  // The frame stays mounted from page to page, and so would its scroll: a
  // topic opened from a scrolled list would open part-way down. A new page
  // starts at its top; a change to the query alone (a filter, a view, a
  // report) keeps the reader's place.
  useLayoutEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [pathname]);

  const { enabled: whyEnabled } = useWhyExplainerFlag();
  const desktop = useMediaQuery("(min-width: 1040px)");
  const [scopeActions, setScopeActions] = React.useState(null);
  const [sourceActions, setSourceActions] = React.useState(null);
  const topicsOn = useTopicsTabEnabled();
  const instantEvalDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const insightsDenied = useFeatureDenied(CAPABILITY.INSIGHTS);
  const denied = {
    [CAPABILITY.INSTANT_EVAL]: instantEvalDenied,
    [CAPABILITY.INSIGHTS]: insightsDenied,
  };

  // One view per project opened, sent once its tab can show (not while the
  // project loads); the tab it opened on rides along.
  const tabRef = useRef(activeTab);
  tabRef.current = activeTab;
  const trackedRef = useRef(undefined);
  useEffect(() => {
    const key = projectId ?? null;
    if (!trackView || trackedRef.current === key) return;
    trackedRef.current = key;
    trackEvent(Events.insightsHubViewed, {
      project_id: key,
      tab: tabRef.current,
    });
  }, [projectId, trackView]);

  const setProject = useCallback(
    (id) => {
      if (id !== undefined && id !== (projectId ?? null))
        // All projects is Topics' cross-project overview.
        navigate(hubPath(id, id ? activeTab : HUB_TABS.TOPICS));
    },
    [navigate, projectId, activeTab],
  );

  const handleTab = useCallback(
    (key) => {
      // Re-clicking the open tab would reset its URL (report, run, question);
      // from a page under the tab (a topic) it goes back to the tab, on the
      // topic's lens, with the topic page's period and filters.
      const tabPath = hubPath(projectId, key);
      if (pathname.replace(/\/$/, "") === tabPath) return;
      const lens =
        key === HUB_TABS.TOPICS && pathname.startsWith(`${tabPath}/`)
          ? pathname.slice(tabPath.length + 1).split("/")[0]
          : null;
      const to = lens ? `${tabPath}?${topicsTabSearch(lens, search)}` : tabPath;
      if (key !== activeTab) {
        trackEvent(Events.insightsHubTabChanged, {
          project_id: projectId ?? null,
          from_tab: activeTab,
          to_tab: key,
        });
      }
      navigate(to);
    },
    [navigate, pathname, search, projectId, activeTab],
  );

  const hasReports = tabs.includes(HUB_TABS.REPORTS);
  const context = useMemo(
    () => ({
      inHub: true,
      projectId: projectId ?? null,
      hasReports,
      setProject,
      scopeActions,
      sourceActions,
    }),
    [projectId, hasReports, setProject, scopeActions, sourceActions],
  );

  // Session Replay records the hub as an empty box, portals included.
  return (
    <InsightsHubContext.Provider value={context}>
      <Helmet>
        <title>Insights</title>
      </Helmet>
      <InsightsReplayScope>
        <Box
          {...INSIGHTS_REPLAY_BLOCK_PROPS}
          sx={{
            display: "flex",
            flexDirection: "column",
            height: "100vh",
            backgroundColor: "background.paper",
          }}
        >
          <Box sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, flexShrink: 0 }}>
            <PageHeader
              title="Insights"
              info={topicsOn ? undefined : HUB_INFO}
              sx={{ alignItems: "center" }}
              badge={
                topicsOn ? (
                  <HubFit
                    projectId={projectId}
                    activeTab={activeTab}
                    tabs={tabs}
                    denied={denied}
                    onPick={handleTab}
                    buttonRef={fitButtonRef}
                  />
                ) : undefined
              }
              actions={
                <>
                  {topicsOn && projectId && <HubAutoRefresh />}
                  <ProjectPicker projectId={projectId} onChange={setProject} />
                  {desktop && topicsOn && (
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                      <Box
                        ref={setScopeActions}
                        sx={{
                          display: "flex",
                          alignItems: "center",
                          gap: 1,
                          "&:empty": { display: "none" },
                          "&:not(:empty) + *": { display: "none" },
                        }}
                      />
                      <InactiveScope tab={activeTab} projectId={projectId} />
                    </Box>
                  )}
                </>
              }
            />
          </Box>
          {/* Only where the page asks for it, once its content can show: a
              frame shown while data loads, or just before a redirect, would use
              up its one showing. A project with one tab has nothing to relate. */}
          {topicsOn && firstVisitStrip && tabs.length > 1 && (
            <HubFirstVisitStrip onHide={() => fitButtonRef.current?.focus()}>
              <HubFitColumns
                projectId={projectId}
                activeTab={activeTab}
                tabs={tabs}
                denied={denied}
                onPick={handleTab}
                noHandOffs
              />
            </HubFirstVisitStrip>
          )}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              mx: { xs: 1.5, sm: 3 },
              mb: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box
              role="navigation"
              aria-label="Insights tabs"
              sx={{
                display: "flex",
                alignItems: "center",
                gap: { xs: 0, sm: 1 },
                overflowX: "auto",
                minWidth: 0,
                flex: 1,
              }}
            >
              {tabs.map((key) => {
                const { label, icon, feature } = TAB_META[key];
                const locked = denied[feature];
                const active = key === activeTab;
                return (
                  <React.Fragment key={key}>
                    <CustomTooltip
                      show
                      describeChild
                      arrow
                      placement="bottom"
                      title={`${locked ? "Enterprise feature · " : ""}${TAB_QUESTION[key]} ${TAB_NOTE[key]}`}
                    >
                      <ButtonBase
                        aria-label={
                          locked ? `${label}, Enterprise feature` : label
                        }
                        aria-pressed={active}
                        onClick={() => handleTab(key)}
                        sx={{
                          px: { xs: 0.75, sm: 1 },
                          gap: 0.75,
                          height: 32,
                          flexShrink: 0,
                          fontSize: 12,
                          lineHeight: "18px",
                          fontWeight: 500,
                          color: active ? "text.primary" : "text.secondary",
                          "&:hover": { color: "text.primary" },
                          "&:focus-visible": {
                            outline: "2px solid",
                            outlineColor: "border.focus",
                            outlineOffset: -2,
                          },
                          ...(active && {
                            "&::after": {
                              content: '""',
                              position: "absolute",
                              bottom: 0,
                              left: 0,
                              right: 0,
                              height: 2,
                              borderRadius: "1px",
                              bgcolor: "primary.main",
                            },
                          }),
                        }}
                      >
                        <Iconify icon={icon} width={16} />
                        {label}
                        {locked && <EnterpriseMark compact />}
                      </ButtonBase>
                    </CustomTooltip>
                    {key === HUB_TABS.REPORTS &&
                      projectId &&
                      whyEnabled &&
                      !locked &&
                      trackView && <ChangeBadge projectId={projectId} />}
                  </React.Fragment>
                );
              })}
            </Box>
            {desktop && (
              <Box
                ref={setSourceActions}
                sx={{ display: "flex", alignItems: "center", gap: 1 }}
              />
            )}
            <AssistantButton />
          </Box>
          <Box
            ref={scrollRef}
            sx={{
              flex: 1,
              minHeight: 0,
              height: "100%",
              overflow: "auto",
              backgroundColor: "background.paper",
            }}
          >
            {children}
          </Box>
        </Box>
      </InsightsReplayScope>
    </InsightsHubContext.Provider>
  );
}

HubFrame.propTypes = {
  projectId: PropTypes.string,
  // The project's source: a voice (simulator) project has no Sessions or
  // Users for 2 and 3 to open.
  projectSource: PropTypes.string,
  activeTab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  tabs: PropTypes.arrayOf(PropTypes.oneOf(Object.values(HUB_TABS))).isRequired,
  trackView: PropTypes.bool,
  firstVisitStrip: PropTypes.bool,
  children: PropTypes.node,
};
