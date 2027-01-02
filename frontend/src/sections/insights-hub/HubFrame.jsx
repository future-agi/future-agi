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
import { LAST_DAYS } from "src/sections/topics/why/whatChanged";
import { pillText, useChangesSummary } from "src/sections/topics/why/whyEntry";
import { useWhyExplainerFlag } from "src/sections/topics/why/whyExplainerFlag";
import Iconify from "src/components/iconify";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import {
  CAPABILITY,
  useFeatureAllowed,
  useFeatureDenied,
} from "src/hooks/useCapabilities";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "src/utils/insights-telemetry";
import InsightsReplayScope from "src/components/insights-replay-scope";
import {
  FalconIcon,
  useOpenFalconAI,
} from "src/sections/falcon-ai/components/FalconAIFab";
import { FALCON_KEY_CAP } from "src/sections/falcon-ai/shortcut";
import HubAutoRefresh from "./HubAutoRefresh";
import HubFirstVisitStrip from "./HubFirstVisitStrip";
import HubFitCost from "./HubFitCost";
import HubTopicsHow from "./HubTopicsHow";
import useHubShortcuts from "./useHubShortcuts";
import { HUB_DATE_PILL_WIDTH, InsightsHubContext } from "./hubContext";
import {
  HUB_TAB_LABELS,
  HUB_TABS,
  hubPath,
  projectKindLabel,
  projectUnitWord,
  topicsTabSearch,
} from "./insightsHubLinks";
import { useTopicsTabEnabled } from "src/sections/topics/topicsTabFlag";

// The Insights hub's chrome: title, project picker, tab row, then the tab.
// With Topics on, a first visit also gets a compact strip above the tab row.
// No toolbar row: each tab brings its own controls (Topics its lens switch,
// Ask and Reports their scope).

const TAB_META = {
  [HUB_TABS.TOPICS]: {
    label: HUB_TAB_LABELS[HUB_TABS.TOPICS],
    icon: "solar:widget-4-linear",
    feature: CAPABILITY.INSIGHTS,
  },
  [HUB_TABS.ASK]: {
    label: HUB_TAB_LABELS[HUB_TABS.ASK],
    icon: "solar:magic-stick-3-linear",
    feature: CAPABILITY.INSTANT_EVAL,
  },
  [HUB_TABS.REPORTS]: {
    label: HUB_TAB_LABELS[HUB_TABS.REPORTS],
    icon: "solar:stars-minimalistic-linear",
    feature: CAPABILITY.INSIGHTS,
  },
};

// The hub and its third tab are both called Insights, so a text beside the
// hub's title says "tab" where it means the tab.
const HUB_INFO =
  "The Ask tab answers one question for every row. The Insights tab finds patterns in a sample.";

// Each tab's question is its tooltip on the tab row. With Topics on, the ⓘ
// beside the title opens "How they fit together" instead of HUB_INFO: the
// project's tabs in order, each a link to it under its question, the
// hand-offs between them and, on a project's Topics tab, how Topics counts.
const TAB_QUESTION = {
  [HUB_TABS.TOPICS]: "What's happening?",
  [HUB_TABS.ASK]: "Is this happening?",
  [HUB_TABS.REPORTS]: "Why is it happening?",
};
// After its question, what each tab does, in the project's unit (a session,
// a run or a call): the tab row's tooltip says it in full, and How they fit
// together in one short line under each column.
const TAB_TIP = {
  [HUB_TABS.TOPICS]: (unit) =>
    `Finds groups on its own in every ${unit}, always on.`,
  [HUB_TABS.ASK]: (unit) =>
    `Jev, the AI judge, answers your yes/no or category question for every ${unit}. Each question is saved as an Instant eval.`,
  [HUB_TABS.REPORTS]: () =>
    "Reads a sample in depth and writes a report with evidence.",
};
const TAB_NOTE = {
  [HUB_TABS.TOPICS]: (unit) => `Groups every ${unit}, always on`,
  [HUB_TABS.ASK]: (unit) => `Your yes/no question, every ${unit}`,
  [HUB_TABS.REPORTS]: () => "A deep report on a sample",
};
// Each hand-off goes from one or more tabs to another. One shows where the
// project has its destination and at least one of its sources.
const HAND_OFFS = [
  {
    from: [HUB_TABS.TOPICS],
    to: HUB_TABS.ASK,
    label: (unit) => `check one thing in every ${unit} of this topic`,
  },
  {
    from: [HUB_TABS.TOPICS],
    to: HUB_TABS.REPORTS,
    label: () => "explain this topic",
  },
  {
    from: [HUB_TABS.ASK, HUB_TABS.REPORTS],
    to: HUB_TABS.TOPICS,
    label: () => "track as a topic",
  },
];
const FIT_TIP = "How the Topics, Ask and Insights tabs fit together";
// The popover is wider where it also shows how Topics counts.
const FIT_WIDTH = 420;
const FIT_WIDTH_WITH_HOW = 640;

// The hand-offs a project's tabs allow, each from the tabs it has.
function handOffsFor(tabs, unit) {
  return HAND_OFFS.flatMap(({ from, to, label }) => {
    const sources = from.filter((tab) => tabs.includes(tab));
    if (!tabs.includes(to) || sources.length === 0) return [];
    return [{ from: sources, to, label: label(unit) }];
  });
}

// The unit the open project counts in, from the project list the picker
// reads (its kind): "session" with no project picked.
function useProjectUnit(projectId) {
  const projects = useObserveProjectList();
  const row = (projects.data ?? []).find(
    (project) => projectId && project.value === projectId,
  );
  return projectUnitWord(row?.kind, row?.source);
}

// Whether the project's unit word is settled: with a project, once the
// project list has been read (or failed, when the default word stays).
function useProjectUnitKnown(projectId) {
  const projects = useObserveProjectList();
  return !projectId || !projects.isLoading;
}

function FitTab({
  tab,
  projectId,
  isActive,
  locked = false,
  compact = false,
  unit = "session",
  onPick,
}) {
  const { label, icon } = TAB_META[tab];
  const { pathname, search, hash } = useLocation();
  // Compact (the first-visit strip) drops the one-line note, so the note is
  // its tooltip; the popover's column says where it leads.
  const tip = compact ? TAB_NOTE[tab](unit) : `Open the ${label} tab`;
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
          color: "text.primary",
          flexShrink: 0,
        }}
      >
        <Iconify icon={icon} width={14} />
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
            color: "text.primary",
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
            {TAB_NOTE[tab](unit)}
          </Typography>
        )}
      </Box>
    </>
  );
  const name = `${label}, ${TAB_QUESTION[tab]}${
    locked ? ", Enterprise feature" : ""
  }`;

  // On All projects (no project) a column still opens its tab: Topics'
  // cross-project overview, or Ask's and Reports' pick-a-project page.
  return (
    <CustomTooltip
      show
      describeChild
      title={tip}
      placement="bottom"
      arrow
      size="small"
      type="black"
    >
      <ButtonBase
        component={RouterLink}
        // The open tab's link is the page as it stands (its report or run),
        // so copying it or opening it in a new tab keeps them.
        to={isActive ? { pathname, search, hash } : hubPath(projectId, tab)}
        aria-label={name}
        aria-current={isActive ? "page" : undefined}
        onClick={(event) => {
          // Through the tab row's handler: it records the change and keeps
          // the open tab's URL. A modified click opens a new tab as a link
          // does.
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
          "&:hover": {
            bgcolor: isActive ? "action.selected" : "action.hover",
          },
          "&.Mui-focusVisible": focusRing,
        }}
      >
        {body}
      </ButtonBase>
    </CustomTooltip>
  );
}

FitTab.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  projectId: PropTypes.string,
  isActive: PropTypes.bool.isRequired,
  locked: PropTypes.bool,
  compact: PropTypes.bool,
  unit: PropTypes.string,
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
  const unit = useProjectUnit(projectId);
  const handOffs = noHandOffs ? [] : handOffsFor(tabs, unit);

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
                <Iconify icon="solar:arrow-right-linear" width={14} />
              </Box>
            )}
            <FitTab
              tab={tab}
              projectId={projectId}
              isActive={tab === activeTab}
              locked={Boolean(denied[TAB_META[tab].feature])}
              compact={noHandOffs}
              unit={unit}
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
                  width={11}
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

function HubFit({
  projectId,
  activeTab,
  tabs,
  denied,
  insightsAllowed,
  onPick,
  buttonRef,
}) {
  const popover = usePopover();
  const titleId = useId();
  const dialogId = useId();
  const open = Boolean(popover.open);
  // On a project's Topics tab the popover also says how Topics counts,
  // only when the organization can read Insights / Topics endpoints.
  const withHow =
    activeTab === HUB_TABS.TOPICS && Boolean(projectId) && insightsAllowed;
  const pick = (tab) => {
    popover.onClose();
    onPick(tab);
  };

  return (
    <>
      {/* A press closes the tip (CustomTooltip), so it never covers the
          popover it opens. */}
      <CustomTooltip
        show
        describeChild
        arrow
        placement="bottom"
        title={FIT_TIP}
      >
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
          <Iconify icon="solar:info-circle-linear" width={13} />
        </IconButton>
      </CustomTooltip>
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
              <Iconify icon="solar:close-linear" width={14} />
            </IconButton>
          </Box>
          <HubFitColumns
            projectId={projectId}
            activeTab={activeTab}
            tabs={tabs}
            denied={denied}
            onPick={pick}
          />
          {projectId && insightsAllowed && (
            <HubFitCost projectId={projectId} tabs={tabs} />
          )}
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
  insightsAllowed: PropTypes.bool.isRequired,
  onPick: PropTypes.func.isRequired,
  buttonRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
};

const SCOPE_GROUP = "Scope";
const PROJECTS_GROUP = "Projects";

// What a switch says: a project's data now fills the page. All projects
// works on Topics only: on Topics it shows every project together; on Ask
// or Reports the tab stays, asking for a project.
const switchedText = (option, tab) => {
  if (option.value)
    return `Switched to ${option.label}. Everything on this page now uses its data.`;
  return tab === HUB_TABS.TOPICS
    ? "Showing all projects together. Click a project to open its topics."
    : "All projects works on the Topics tab. Pick a project here, or switch to Topics.";
};

// Searchable: type part of a name to narrow the list. With Topics on, the
// menu has two groups: Scope, holding All projects (which only Topics
// reads), then Projects, each with its kind where the list says it.
function ProjectPicker({ projectId, activeTab, onChange }) {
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
  // What was typed to narrow the list; closing the menu (Escape, a pick or
  // leaving the field) puts the picked project's name back, so the menu
  // opens again on every project.
  const [typed, setTyped] = useState(null);
  return (
    <Autocomplete
      size="small"
      options={options}
      value={value}
      inputValue={typed ?? value?.label ?? ""}
      onInputChange={(_event, text, reason) => {
        if (reason === "input") setTyped(text);
      }}
      onClose={() => setTyped(null)}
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
        enqueueSnackbar(switchedText(option, activeTab), { variant: "info" });
        onChange(option.value);
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          placeholder="Select project"
          inputProps={{
            ...params.inputProps,
            "aria-label": "Project",
            title: value?.label,
          }}
        />
      )}
      sx={{
        // As wide as the name asks for, within bounds; its tooltip says a
        // longer one in full.
        width: {
          xs: "min(45vw, 200px)",
          sm: `clamp(200px, calc(${value?.label.length ?? 0}ch + 56px), 320px)`,
        },
        "& .MuiInputBase-root": { minHeight: 30 },
        "& .MuiInputBase-input": { textOverflow: "ellipsis" },
      }}
      slotProps={{
        paper: {
          sx: {
            "& .MuiAutocomplete-groupLabel": {
              typography: "s3",
              fontWeight: 500,
              color: "text.tertiary",
              lineHeight: "28px",
              px: 1.5,
            },
          },
        },
      }}
    />
  );
}

ProjectPicker.propTypes = {
  projectId: PropTypes.string,
  activeTab: PropTypes.oneOf(Object.values(HUB_TABS)),
  onChange: PropTypes.func.isRequired,
};

// The assistant's button in the tab row, on phones only: from sm up the
// floating assistant button (FalconAIFab) shows instead, and it is hidden
// below sm. Cmd/Ctrl+I opens the assistant everywhere.
function AssistantButton() {
  const openAssistant = useOpenFalconAI();
  return (
    <Box
      data-testid="hub-assistant-xs"
      sx={{ display: { xs: "inline-flex", sm: "none" }, flexShrink: 0 }}
    >
      <CustomTooltip
        title={`Falcon AI (${FALCON_KEY_CAP})`}
        show
        placement="bottom"
        arrow
      >
        <IconButton
          aria-label="Ask Falcon AI"
          onClick={openAssistant}
          size="small"
          sx={{ flexShrink: 0, color: "text.secondary" }}
        >
          <FalconIcon sx={{ fontSize: 18 }} />
        </IconButton>
      </CustomTooltip>
    </Box>
  );
}

// Keep a stable header when the displayed report or question owns its scope.
// The live date and filter controls replace this slot once a Topics view
// mounts. The same two controls stay on every Insights screen, in the shape
// of Topics' own (an icon, the words and a chevron, Filter beside it), muted
// and inert, so the picker and pills barely move; the tooltip says where
// this page sets its range instead. Where the page owns its scope the inert
// date names no range: the page's own (a question's Past 30D, a report's
// week) is the one that counts, and a range named here could contradict it.
const TOPICS_DATE_LABEL = "Past 7D";
const OWN_SCOPE_DATE_LABEL = "Date range";
// The live pills' shape (topics/explore/TopicsScope.jsx), so the inert ones
// take the same room.
const PILL_SX = {
  minHeight: 28,
  px: 1,
  gap: 0.75,
  border: "1px solid",
  borderRadius: "6px",
  borderColor: "divider",
  color: "text.tertiary",
  typography: "s1",
  fontWeight: 500,
};
// Either label takes the width the live date pill does, so the header keeps
// its place from page to page.
const DATE_PILL_SX = { ...PILL_SX, minWidth: HUB_DATE_PILL_WIDTH };

// The changes list (/reports/why) reads the last two weeks; an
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
        ? `The ${LAST_DAYS}`
        : "Set by the change being explained"
      : tab === HUB_TABS.ASK
        ? "Set in the question’s scope"
        : tab === HUB_TABS.REPORTS
          ? "Set in the report’s data step"
          : "Set by this view";
  return (
    <CustomTooltip show describeChild title={tip} arrow placement="bottom">
      <Box component="span" tabIndex={0} sx={{ display: "flex", gap: 1 }}>
        <ButtonBase disabled aria-disabled="true" sx={DATE_PILL_SX}>
          <Iconify
            icon="solar:calendar-linear"
            width={14}
            sx={{ color: "text.disabled" }}
          />
          {ownScope ? OWN_SCOPE_DATE_LABEL : TOPICS_DATE_LABEL}
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={11}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
        </ButtonBase>
        <ButtonBase disabled aria-disabled="true" sx={PILL_SX}>
          <Iconify
            icon="solar:filter-linear"
            width={14}
            sx={{ color: "text.disabled" }}
          />
          Filter
        </ButtonBase>
      </Box>
    </CustomTooltip>
  );
}
InactiveScope.propTypes = {
  tab: PropTypes.string.isRequired,
  projectId: PropTypes.string,
};

// The date pill of a page that reads one fixed range (All projects reads
// the past 7 days), muted and inert as above, its tooltip naming the range.
export function InertDatePill({ label, tip }) {
  return (
    <CustomTooltip show describeChild title={tip} arrow placement="bottom">
      <Box component="span" tabIndex={0} sx={{ display: "flex" }}>
        <ButtonBase disabled aria-disabled="true" sx={DATE_PILL_SX}>
          <Iconify
            icon="solar:calendar-linear"
            width={14}
            sx={{ color: "text.disabled" }}
          />
          {label}
          <Iconify
            icon="solar:alt-arrow-down-linear"
            width={11}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
        </ButtonBase>
      </Box>
    </CustomTooltip>
  );
}
InertDatePill.propTypes = {
  label: PropTypes.string.isRequired,
  tip: PropTypes.string.isRequired,
};

// Keep the change link separate from Reports so each is independently
// focusable. It counts the changes a saved explanation names as what moved a
// number, never one that moved nothing. "N new" are those since this browser
// last opened What changed, every one when it never did; with none new it
// reads "N changes", and stays on every Insights screen of the project (the
// design's changesBadge). Its tooltip says how many there are, over which
// days. It shows only with at least one: nothing while the count loads,
// cannot be read, or is zero. It reads the changes summary the Topics pill
// reads, and What changed's line says the same count beside every change
// detected.
function ChangeBadge({ projectId }) {
  const { summary } = useChangesSummary(projectId);
  const changes = pillText(summary);
  if (!changes) return null;
  const { changes: count, fresh } = summary;
  const inDays = `${changes} moved a number in the ${LAST_DAYS}`;
  const tip =
    summary.seen && fresh > 0 && fresh < count
      ? `${inDays} · ${fresh} new since you last looked`
      : inDays;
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
          fontSize: 10,
          fontWeight: 500,
          lineHeight: "14px",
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
        {fresh > 0 ? `${fresh} new` : changes}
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
  autoRefresh = true,
  children,
}) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const fitButtonRef = useRef(null);
  const scrollRef = useRef(null);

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
  const insightsCapability = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const insightsAllowed = Boolean(
    insightsCapability.allowed &&
      !insightsCapability.isLoading &&
      !insightsDenied,
  );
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

  const unit = useProjectUnit(projectId);
  const unitKnown = useProjectUnitKnown(projectId);

  const setProject = useCallback(
    (id) => {
      // All projects stays on the tab: Topics' cross-project overview, or
      // Ask's and Reports' pick-a-project page.
      if (id !== undefined && id !== (projectId ?? null))
        navigate(hubPath(id, activeTab));
    },
    [navigate, projectId, activeTab],
  );

  // The Topics tab's own query (its lens, period and filters), kept for the
  // open project while the hub is open: Ask and Reports ignore it, and a
  // trip to them and back through the tab row returns to the same view.
  const topicsSearch = useRef({ projectId, search: "" });
  useEffect(() => {
    if (topicsSearch.current.projectId !== projectId)
      topicsSearch.current = { projectId, search: "" };
    const topicsPath = hubPath(projectId, HUB_TABS.TOPICS);
    if (!projectId || pathname.replace(/\/$/, "") !== topicsPath) return;
    const kept = new URLSearchParams(search);
    // A preview (?state=) is for the one visit.
    kept.delete("state");
    topicsSearch.current.search = kept.toString();
  }, [projectId, pathname, search]);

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
      const kept =
        key === HUB_TABS.TOPICS && topicsSearch.current.projectId === projectId
          ? topicsSearch.current.search
          : "";
      let to = tabPath;
      if (lens) to = `${tabPath}?${topicsTabSearch(lens, search)}`;
      else if (kept) to = `${tabPath}?${kept}`;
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

  // 1, 2, 3, T and A, as on the Observe tab bar; T and A open their tab as
  // the tab row does.
  useHubShortcuts({
    projectId,
    source: projectSource,
    tabs,
    onTab: handleTab,
  });

  const hasReports = tabs.includes(HUB_TABS.REPORTS);
  const context = useMemo(
    () => ({
      inHub: true,
      projectId: projectId ?? null,
      hasReports,
      setProject,
      scopeActions,
      sourceActions,
      // What one of the project's units is called: "session", "run" (an
      // agent) or "call" (voice), and whether that is settled yet.
      unitWord: unit,
      unitKnown,
    }),
    [
      projectId,
      hasReports,
      setProject,
      scopeActions,
      sourceActions,
      unit,
      unitKnown,
    ],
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
            // As tall as the page's area, which on a phone is the window less
            // the bar above it; a notice above the hub scrolls away.
            height: "100%",
            flexShrink: 0,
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
                    insightsAllowed={insightsAllowed}
                    onPick={handleTab}
                    buttonRef={fitButtonRef}
                  />
                ) : undefined
              }
              actions={
                <>
                  {topicsOn &&
                    (projectId && autoRefresh ? (
                      <HubAutoRefresh />
                    ) : (
                      // Its place kept where it isn't offered (no project,
                      // or one that can't be shown), so the picker and the
                      // pills keep their place from page to page.
                      <Box
                        aria-hidden="true"
                        data-testid="hub-auto-refresh-slot"
                        sx={{ visibility: "hidden", pointerEvents: "none" }}
                      >
                        <HubAutoRefresh />
                      </Box>
                    ))}
                  <ProjectPicker
                    projectId={projectId}
                    activeTab={activeTab}
                    onChange={setProject}
                  />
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
                      title={`${locked ? "Enterprise feature · " : ""}${TAB_QUESTION[key]} ${TAB_TIP[key](unit)}`}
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
                          fontSize: 11,
                          lineHeight: "16px",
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
                        <Iconify icon={icon} width={14} />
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
  // Offer Auto refresh (off for a project that can't be shown).
  autoRefresh: PropTypes.bool,
  children: PropTypes.node,
};
