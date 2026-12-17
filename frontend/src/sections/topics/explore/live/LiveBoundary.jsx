import React, { lazy, Suspense, useEffect, useState } from "react";
import PropTypes from "prop-types";
import TopicsActionSlot from "../../TopicsActionSlot";
import { Alert, Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import {
  Link as RouterLink,
  useOutletContext,
  useSearchParams,
} from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { HUB_TABS } from "src/sections/insights-hub/insightsHubLinks";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useInsightsConfigs } from "src/sections/projects/Insights/insightsApi";
import { useTopicsConfig, errorStatus, unitWords } from "../api/configApi";
import { isTopicSource } from "../topicsFromInsights";
import LiveSettings from "./LiveSettings";
import TopicsSettingsDrawer from "./customize/TopicsSettingsDrawer";

const LiveDashboard = lazy(() => import("./LiveDashboard"));
const pending = (
  <Skeleton
    variant="rounded"
    sx={{ mx: 3, mt: 2 }}
    height={240}
    aria-label="Loading live Topics"
  />
);

function Onboarding({ projectId, config, canWrite, onSettings }) {
  const units = unitWords(config);
  return (
    <Stack
      component="section"
      aria-label="Get started with Topics"
      gap={3}
      alignItems="center"
      sx={{
        mx: "auto",
        px: { xs: 2, sm: 4 },
        py: { xs: 4, sm: 8 },
        maxWidth: 860,
      }}
    >
      <Stack gap={1} alignItems="center" sx={{ textAlign: "center" }}>
        <Iconify
          icon="solar:widget-4-linear"
          width={28}
          sx={{ color: "text.secondary" }}
        />
        <Typography component="h2" sx={{ fontSize: 20, fontWeight: 600 }}>
          Discover what users need
        </Typography>
        <Typography variant="body2" color="text.secondary">
          Group incoming {units.many} as they finish.
        </Typography>
      </Stack>
      <Box
        sx={{
          display: "grid",
          width: "100%",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(3,minmax(0,1fr))" },
          border: 1,
          borderColor: "divider",
          borderRadius: "8px",
        }}
      >
        {[
          [
            "solar:chat-round-line-linear",
            "What users want",
            "Group similar requests",
          ],
          [
            "solar:danger-circle-linear",
            "Where it falls short",
            "Find frequent failures",
          ],
          ["solar:map-linear", "What’s emerging", "Review new topics"],
        ].map(([icon, title, note], i) => (
          <Stack
            key={title}
            gap={0.5}
            sx={{
              p: 2,
              borderLeft: { sm: i ? 1 : 0 },
              borderTop: { xs: i ? 1 : 0, sm: 0 },
              borderColor: { xs: "divider", sm: "divider" },
            }}
          >
            <Iconify
              icon={icon}
              width={20}
              sx={{ mb: 0.5, color: "text.secondary" }}
            />
            <Typography variant="m3" sx={{ fontWeight: 600 }}>
              {title}
            </Typography>
            <Typography variant="s1" color="text.secondary">
              {note}
            </Typography>
          </Stack>
        ))}
      </Box>
      {canWrite ? (
        <Stack
          direction="row"
          flexWrap="wrap"
          gap={1.5}
          alignItems="center"
          justifyContent="center"
        >
          <Button variant="contained" color="inherit" onClick={onSettings}>
            Set up live Topics
          </Button>
          <Button
            component={RouterLink}
            to={`${paths.dashboard.insightsHub.tab(projectId, HUB_TABS.REPORTS)}?${new URLSearchParams({ new: 1, lens: "usage" })}`}
            color="inherit"
          >
            Run report
          </Button>
        </Stack>
      ) : (
        <Typography variant="s1" color="text.secondary">
          Ask an admin to enable live Topics.
        </Typography>
      )}
    </Stack>
  );
}
Onboarding.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onSettings: PropTypes.func.isRequired,
};

// A project whose live config is active always shows the live dashboard;
// saved reports live under the Reports tab. A project that is not live keeps
// the report-based view (`children`), with a way to set up live Topics.
export default function LiveBoundary({ projectId, children }) {
  const [settings, setSettings] = useState(false);
  // Settings' "+ Add grouping" opens the New grouping drawer on the page.
  const [adding, setAdding] = useState(false);
  const project = useOutletContext()?.project;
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
  if (config.isLoading || (checkReports && reports.isLoading)) return pending;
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
    return (
      <Alert
        severity="warning"
        sx={{ m: 3 }}
        action={<Button onClick={() => config.refetch()}>Retry</Button>}
      >
        Live Topics unavailable
      </Alert>
    );
  }
  return (
    <>
      {active ? (
        <Suspense fallback={pending}>
          <LiveDashboard
            projectId={projectId}
            config={item}
            canWrite={canWrite}
            onSettings={() => setSettings(true)}
            onRefresh={config.refetch}
            addGrouping={adding}
            onAddGroupingClosed={() => setAdding(false)}
          />
        </Suspense>
      ) : firstUse ? (
        <Onboarding
          projectId={projectId}
          config={item}
          canWrite={canWrite}
          onSettings={() => setSettings(true)}
        />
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
          onAddGrouping={() => {
            setSettings(false);
            setAdding(true);
          }}
          onClose={() => setSettings(false)}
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
};
