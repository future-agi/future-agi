import React, { useCallback, useEffect, useMemo, useRef } from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import { Box, MenuItem, Select } from "@mui/material";
import { useLocation, useNavigate } from "react-router-dom";
import PageHeader from "src/components/page-header";
import FixedTab from "src/components/observe-tabs/FixedTab";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { InsightsHubContext } from "./hubContext";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// The Insights hub's chrome: title, project picker, tab row, then the tab.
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
    icon: "solar:chat-round-line-linear",
    feature: CAPABILITY.INSTANT_EVAL,
  },
  [HUB_TABS.REPORTS]: {
    label: "Reports",
    icon: "solar:document-text-linear",
    feature: CAPABILITY.INSIGHTS,
  },
};

const HUB_INFO =
  "Ask answers one question for every row. Reports find patterns in a sample.";
const TOPICS_INFO = `Topics shows the newest report per lens, as a sample. ${HUB_INFO}`;

function ProjectPicker({ projectId, onChange }) {
  const projects = useObserveProjectList();
  const options = projects.data ?? [];
  // A project the list does not hold (still loading, or a bad link) shows
  // the placeholder instead of an out-of-range value.
  const value = options.some((o) => o.value === projectId) ? projectId : "";
  return (
    <Select
      size="small"
      value={value}
      displayEmpty
      disabled={projects.isLoading}
      onChange={(event) => onChange(event.target.value)}
      inputProps={{ "aria-label": "Project" }}
      renderValue={(selected) =>
        options.find((o) => o.value === selected)?.label ?? "Select project"
      }
      sx={{ minWidth: 200 }}
    >
      {options.map((option) => (
        <MenuItem key={option.value} value={option.value}>
          {option.label}
        </MenuItem>
      ))}
    </Select>
  );
}

ProjectPicker.propTypes = {
  projectId: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

export default function HubFrame({
  projectId,
  activeTab,
  tabs,
  trackView = true,
  children,
}) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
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
      if (id && id !== projectId) navigate(hubPath(id, activeTab));
    },
    [navigate, projectId, activeTab],
  );

  const handleTab = useCallback(
    (key) => {
      // Re-clicking the open tab would reset its URL (report, run, question);
      // from a page under the tab (a topic) it goes back to the tab, on the
      // topic's lens.
      const tabPath = hubPath(projectId, key);
      if (pathname === tabPath) return;
      const lens =
        key === HUB_TABS.TOPICS && pathname.startsWith(`${tabPath}/`)
          ? pathname.slice(tabPath.length + 1).split("/")[0]
          : null;
      const to = lens
        ? `${tabPath}?${new URLSearchParams({ lens })}`
        : tabPath;
      if (key !== activeTab) {
        trackEvent(Events.insightsHubTabChanged, {
          project_id: projectId ?? null,
          from_tab: activeTab,
          to_tab: key,
        });
      }
      navigate(to);
    },
    [navigate, pathname, projectId, activeTab],
  );

  const context = useMemo(
    () => ({ inHub: true, projectId: projectId ?? null, setProject }),
    [projectId, setProject],
  );

  return (
    <InsightsHubContext.Provider value={context}>
      <Helmet>
        <title>Insights</title>
      </Helmet>
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          height: "100vh",
          backgroundColor: "background.paper",
        }}
      >
        <Box sx={{ px: 2, pt: 2, flexShrink: 0 }}>
          <PageHeader
            title="Insights"
            info={tabs.includes(HUB_TABS.TOPICS) ? TOPICS_INFO : HUB_INFO}
            actions={
              <ProjectPicker projectId={projectId} onChange={setProject} />
            }
          />
        </Box>
        <Box
          role="navigation"
          aria-label="Insights tabs"
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.5,
            px: 2,
            pb: 1,
            flexShrink: 0,
          }}
        >
          {tabs.map((key) => (
            <FixedTab
              key={key}
              tabKey={key}
              label={TAB_META[key].label}
              icon={TAB_META[key].icon}
              isActive={key === activeTab}
              locked={denied[TAB_META[key].feature]}
              onClick={handleTab}
            />
          ))}
        </Box>
        <Box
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
    </InsightsHubContext.Provider>
  );
}

HubFrame.propTypes = {
  projectId: PropTypes.string,
  activeTab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  tabs: PropTypes.arrayOf(PropTypes.oneOf(Object.values(HUB_TABS)))
    .isRequired,
  trackView: PropTypes.bool,
  children: PropTypes.node,
};
