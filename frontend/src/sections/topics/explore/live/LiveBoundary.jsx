import React, { lazy, Suspense, useEffect, useState } from "react";
import PropTypes from "prop-types";
import TopicsActionSlot from "../../TopicsActionSlot";
import { Alert, Button, Skeleton } from "@mui/material";
import { useOutletContext, useSearchParams } from "react-router-dom";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useInsightsConfigs } from "src/sections/projects/Insights/insightsApi";
import { useTopicsConfig, errorStatus } from "../api/configApi";
import { isTopicSource } from "../topicsFromInsights";
import LiveSettings from "./LiveSettings";
import SetupTopics from "./customize/SetupTopics";
import TopicsSettingsDrawer from "./customize/TopicsSettingsDrawer";

const LiveDashboard = lazy(() => import("./LiveDashboard"));
// Live Topics could not be read, with a retry.
const unavailable = (onRetry) => (
  <Alert
    severity="warning"
    sx={{ m: 3 }}
    action={<Button onClick={onRetry}>Retry</Button>}
  >
    Live Topics unavailable
  </Alert>
);
const pending = (
  <Skeleton
    variant="rounded"
    sx={{ mx: 3, mt: 2 }}
    height={240}
    aria-label="Loading live Topics"
  />
);

// A project whose live config is active always shows the live dashboard;
// saved reports live under the Reports tab. A project with no report shows
// what Topics would find and how to set it up. A project that is not live
// but has a report keeps the report-based view (`children`), with a way to
// set up live Topics.
//
// `preview` (?state=loading|error|empty) shows live Topics' own states: its
// loading placeholder, its error, or the setup page a project without Topics
// opens on, as the person would see it, without reading the sample it would
// start on its own.
export default function LiveBoundary({ projectId, children, preview = null }) {
  const [settings, setSettings] = useState(false);
  // Settings' "+ Add grouping" opens the New grouping drawer on the page.
  const [adding, setAdding] = useState(false);
  const project = useOutletContext()?.project;
  const addGrouping = () => {
    setSettings(false);
    setAdding(true);
  };
  const [params, setParams] = useSearchParams();
  const canWrite = useCanStartRuns();
  // ?settings=1 (the hub's "Open Settings") opens the settings once for
  // someone who may change them, then leaves the URL. A viewer's is ignored.
  const openSettings = params.get("settings") === "1" && canWrite;
  useEffect(() => {
    if (!openSettings) return;
    setSettings(true);
    setParams(
      (before) => {
        const next = new URLSearchParams(before);
        next.delete("settings");
        return next;
      },
      { replace: true },
    );
  }, [openSettings, setParams]);
  const config = useTopicsConfig(projectId);
  const item = config.data;
  const active = ["live", "paused_credits", "backfilling"].includes(
    item?.status,
  );
  const filtered = params.has("cohort");
  const checkReports = Boolean(
    item && !filtered && !active && !params.has("lens") && !config.isError,
  );
  const reports = useInsightsConfigs(checkReports ? projectId : null);
  const firstUse =
    checkReports && reports.isSuccess && !reports.data?.some(isTopicSource);
  const clearFilters = () =>
    setParams(
      (before) => {
        const next = new URLSearchParams(before);
        next.delete("cohort");
        return next;
      },
      { replace: true },
    );
  if (preview === "loading") return pending;
  if (preview === "error") return unavailable(() => config.refetch());
  if (config.isLoading || (checkReports && reports.isLoading)) return pending;
  if (preview === "empty")
    return (
      <SetupTopics
        projectId={projectId}
        config={item?.project_id === projectId ? item : {}}
        canWrite={canWrite}
        autoStart={false}
      />
    );
  // A live selection never falls through to report data on its own.
  if (filtered && (!active || config.isError || item?.project_id !== projectId))
    return (
      <Alert
        severity="warning"
        sx={{ m: 3 }}
        action={
          <Button color="inherit" onClick={clearFilters}>
            Clear filters
          </Button>
        }
      >
        Live selection unavailable.
      </Alert>
    );
  if (config.isError || item?.project_id !== projectId) {
    // Off on this server. Suppress live data and never reuse a previous
    // project's settings on error. An active project keeps an explicit retry.
    if (!active && [403, 404].includes(errorStatus(config.error)))
      return children;
    return unavailable(() => config.refetch());
  }
  return (
    <>
      {active ? (
        <Suspense fallback={pending}>
          <LiveDashboard
            projectId={projectId}
            config={item}
            canWrite={canWrite}
            // A section id ("groupings") opens the settings there.
            onSettings={(section) =>
              setSettings(typeof section === "string" ? section : true)
            }
            onRefresh={config.refetch}
            addGrouping={adding}
            onAddGroupingClosed={() => setAdding(false)}
          />
        </Suspense>
      ) : firstUse ? (
        <SetupTopics projectId={projectId} config={item} canWrite={canWrite} />
      ) : (
        <>
          {canWrite && (
            <TopicsActionSlot name="sourceActions">
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => setSettings(true)}
                sx={{
                  flexShrink: 0,
                  mx: 1.5,
                  "@media (max-width:1039px)": { mt: 1 },
                }}
              >
                Set up live Topics
              </Button>
            </TopicsActionSlot>
          )}
          {children}
        </>
      )}
      {settings && canWrite && active && (
        <TopicsSettingsDrawer
          projectId={projectId}
          projectName={project?.name}
          config={item}
          onAddGrouping={item.status === "live" ? addGrouping : undefined}
          onClose={() => setSettings(false)}
          section={typeof settings === "string" ? settings : null}
        />
      )}
      {settings && canWrite && !active && (
        <LiveSettings
          projectId={projectId}
          config={item}
          onClose={() => setSettings(false)}
        />
      )}
    </>
  );
}
LiveBoundary.propTypes = {
  projectId: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
  preview: PropTypes.oneOf(["loading", "error", "empty"]),
};
