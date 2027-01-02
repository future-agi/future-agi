import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useOrganization } from "src/contexts/OrganizationContext";
import EscalationSettingsDialog from "./components/EscalationSettingsDialog";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import PageHeader from "src/components/page-header";
import {
  useErrorFeedList,
  useErrorFeedStats,
  useObserveProjectList,
  useObserveProjectScanStatus,
} from "src/api/errorFeed/error-feed";
import { useErrorFeedAlerts } from "src/api/errorFeed/alerts";
import { useIntegrationConnections } from "src/api/integrations";
import ConfigureProject from "src/sections/project-detail/ConfigureProject";
import ErrorFeedFilters from "./components/ErrorFeedFilters";
import ErrorFeedTable from "./components/ErrorFeedTable";
import { deriveFeedPageState, FEED_PAGE_STATE } from "./feedPageState";
import { deriveScanEmptyState } from "src/api/errorFeed/scanStatus";
import {
  selectHasAttributeFilters,
  useErrorFeedApiParams,
  useErrorFeedStatsParams,
  useErrorFeedStore,
} from "./store";
import { useErrorFeedListTimer } from "./errorFeedActionTimers";
import { VIEWER_CANT_CREATE_ALERTS } from "src/sections/projects/runPermission";
import { useCanTriageErrorFeed } from "src/utils/errorFeedPermissions";

// Re-read on every visit/focus: a first Observe project is created by SDK
// instrumentation, not by a mutation this page could invalidate, so a user
// coming back within the catalog's 5-minute freshness window must still see
// it. Bounded to this page; no polling.
const REVALIDATE_ON_ENTRY = {
  refetchOnMount: "always",
  refetchOnWindowFocus: "always",
};

export default function ErrorFeedView() {
  const navigate = useNavigate();
  const [selected, setSelected] = useState([]);
  const [alertBannerDismissed, setAlertBannerDismissed] = useState(false);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [configureProjectId, setConfigureProjectId] = useState(null);
  const { currentWorkspaceId } = useWorkspace();
  const { currentOrganizationId } = useOrganization();
  const canTriage = useCanTriageErrorFeed();
  useEffect(() => {
    setSettingsOpen(false);
    setConfigureProjectId(null);
  }, [currentWorkspaceId, currentOrganizationId]);
  useEffect(() => {
    if (!canTriage) setSelected([]);
  }, [canTriage]);

  const apiParams = useErrorFeedApiParams();
  // A new query or workspace starts with no selection: bulk actions must
  // never act on rows the user can no longer see.
  useEffect(() => {
    setSelected([]);
  }, [apiParams, currentWorkspaceId]);
  const selectedProject = useErrorFeedStore((s) => s.selectedProject);
  const hasAttributeFilters = useErrorFeedStore(selectHasAttributeFilters);
  const feed = useErrorFeedList(apiParams, REVALIDATE_ON_ENTRY);
  useErrorFeedListTimer(apiParams, feed.isFetching, feed.isError);
  const statsParams = useErrorFeedStatsParams();
  const stats = useErrorFeedStats(statsParams, REVALIDATE_ON_ENTRY);
  const catalog = useObserveProjectList(REVALIDATE_ON_ENTRY);
  const alertsQuery = useErrorFeedAlerts();
  const connectionsQuery = useIntegrationConnections();

  const alertRules = alertsQuery.data ?? [];
  const activeAlertCount = alertRules.filter((r) => r.enabled !== false).length;
  const slackConnected = (connectionsQuery.data ?? []).some(
    (c) => c.platform === "slack",
  );
  const escalatingCount = stats.data?.escalating ?? 0;

  const pageState = deriveFeedPageState({ catalog, feed });
  const rows = useMemo(() => feed.data?.data ?? [], [feed.data]);
  // A refetch with the same query can drop rows; keep only visible ids.
  useEffect(() => {
    const visible = new Set(rows.map((r) => r.cluster_id));
    setSelected((prev) => {
      const next = prev.filter((id) => visible.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [rows]);
  const totalCount = feed.data?.total ?? 0;
  const clampPageToTotal = useErrorFeedStore((s) => s.clampPageToTotal);
  const pastEnd =
    pageState === FEED_PAGE_STATE.FEED &&
    rows.length === 0 &&
    totalCount > 0 &&
    (feed.data?.offset ?? 0) >= totalCount;
  useEffect(() => {
    if (pastEnd) clampPageToTotal(totalCount);
  }, [pastEnd, totalCount, clampPageToTotal]);

  const projectOptions = useMemo(
    () => [{ value: "", label: "All Projects" }, ...(catalog.data ?? [])],
    [catalog.data],
  );

  const scopedProjects = useMemo(() => {
    const all = catalog.data ?? [];
    if (!selectedProject) return all;
    const selectedIds = new Set(
      String(selectedProject)
        .split(",")
        .map((id) => id.trim())
        .filter(Boolean),
    );
    if (selectedIds.size === 0) return all;
    return all.filter((project) => selectedIds.has(project.value));
  }, [catalog.data, selectedProject]);

  const checkScanStatus =
    pageState === FEED_PAGE_STATE.FEED &&
    rows.length === 0 &&
    totalCount === 0 &&
    !hasAttributeFilters &&
    scopedProjects.length > 0;
  const scanStatus = useObserveProjectScanStatus(scopedProjects, {
    enabled: checkScanStatus,
  });
  const scanEmptyState = useMemo(
    () =>
      deriveScanEmptyState({
        scopedProjects,
        projectDetails: scanStatus.projects,
        hasError: scanStatus.hasError,
        truncated: scanStatus.truncated,
      }),
    [
      scopedProjects,
      scanStatus.projects,
      scanStatus.hasError,
      scanStatus.truncated,
    ],
  );

  const handleRetry = useCallback(() => {
    // Revalidate the composed page, including malformed 200 responses that
    // render as errors even though React Query marks the request successful.
    feed.refetch();
    catalog.refetch();
  }, [feed, catalog]);

  const handleSelect = (clusterId, checked) => {
    setSelected((prev) =>
      checked ? [...prev, clusterId] : prev.filter((id) => id !== clusterId),
    );
  };

  const handleSelectAll = (checked, ids) => {
    setSelected(checked ? ids : []);
  };

  const handleClearSelection = () => setSelected([]);

  // A Viewer reads the rules but can't create one, so the button only opens
  // the rules for them.
  const offersSetup = canTriage && activeAlertCount === 0;
  const openAlertsSetup = () => {
    const q = new URLSearchParams();
    if (offersSetup) q.set("create", "1");
    if (selectedProject && !String(selectedProject).includes(",")) {
      q.set("project_id", selectedProject);
    }
    const qs = q.toString();
    navigate(`/dashboard/error-feed/alerts${qs ? `?${qs}` : ""}`);
  };

  const alertsButtonVariant = offersSetup ? "contained" : "outlined";

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        flex: 1,
        height: "100%",
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      {/* ── Page Header ── */}
      <Box
        sx={{
          px: 2,
          pt: 2,
          pb: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <PageHeader
          sx={{ mb: 0 }}
          title="Error Feed"
          badge={
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 400,
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {totalCount}
            </Typography>
          }
          description="Agent failures grouped by root cause."
          actions={
            <>
              <Tooltip title="Escalation settings" arrow>
                <span>
                  <IconButton
                    aria-label="Escalation settings"
                    size="small"
                    disabled={!currentWorkspaceId || !currentOrganizationId}
                    onClick={() => setSettingsOpen(true)}
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      color: "text.secondary",
                    }}
                  >
                    <Iconify icon="solar:settings-linear" width={14} />
                  </IconButton>
                </span>
              </Tooltip>
              <Button
                variant={alertsButtonVariant}
                size="small"
                startIcon={<Iconify icon="solar:bell-bing-linear" width={14} />}
                onClick={openAlertsSetup}
                sx={
                  offersSetup
                    ? undefined
                    : { borderColor: "divider", color: "text.primary" }
                }
              >
                {activeAlertCount > 0 ? (
                  <Stack direction="row" alignItems="center" gap={0.75}>
                    <span>Alerts</span>
                    <Box
                      component="span"
                      sx={{
                        width: 6,
                        height: 6,
                        borderRadius: "50%",
                        bgcolor: "status.success.solid",
                      }}
                    />
                    <span>{activeAlertCount} active</span>
                  </Stack>
                ) : offersSetup ? (
                  "Set up alerts"
                ) : (
                  "Alerts"
                )}
              </Button>
              <Button
                variant="outlined"
                size="small"
                startIcon={
                  <SvgColor
                    src="/assets/icons/ic_docs_single.svg"
                    sx={{ width: 14 }}
                  />
                }
                component="a"
                href="https://docs.futureagi.com/docs/error-feed"
                target="_blank"
                sx={{
                  borderColor: "divider",
                  color: "text.secondary",
                  "&:hover": { borderColor: "border.hover" },
                }}
              >
                Docs
              </Button>
            </>
          }
        />
      </Box>

      {settingsOpen && (
        <EscalationSettingsDialog
          key={`${currentOrganizationId}:${currentWorkspaceId}`}
          open
          organizationId={currentOrganizationId}
          workspaceId={currentWorkspaceId}
          onClose={() => setSettingsOpen(false)}
        />
      )}

      {configureProjectId && (
        <ConfigureProject
          open
          id={configureProjectId}
          module="observe"
          onClose={() => setConfigureProjectId(null)}
          refreshGrid={handleRetry}
        />
      )}

      {/* ── Content ── */}
      <Box
        sx={{
          flex: 1,
          overflow: "hidden",
          display: "flex",
          flexDirection: "column",
          gap: 1.25,
          p: 2,
        }}
      >
        {/* Unmissable but calm Slack & email alert setup strip when no alerts are active */}
        {!alertsQuery.isLoading &&
          !alertsQuery.isError &&
          activeAlertCount === 0 &&
          !alertBannerDismissed && (
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              gap={1.5}
              sx={{
                px: 1.5,
                py: 0.9,
                borderRadius: "6px",
                border: "1px solid",
                borderColor: "status.warning.border",
                bgcolor: "status.warning.bg",
                flexShrink: 0,
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                gap={1}
                sx={{ minWidth: 0 }}
              >
                <Iconify
                  icon="solar:bell-bing-linear"
                  width={14}
                  sx={{ color: "status.warning.fg", flexShrink: 0 }}
                />
                <Typography typography="s2" color="text.primary" noWrap>
                  <strong>
                    {slackConnected
                      ? "No Slack or email alerts active"
                      : "Slack & email alerts are not configured"}
                  </strong>
                  {" — "}
                  {escalatingCount > 0
                    ? `${escalatingCount.toLocaleString()} escalating ${escalatingCount === 1 ? "issue isn't" : "issues aren't"} notifying your team.`
                    : "set up Slack or email notifications when issues escalate."}
                </Typography>
              </Stack>
              <Stack
                direction="row"
                alignItems="center"
                gap={0.75}
                sx={{ flexShrink: 0 }}
              >
                <Tooltip
                  title={canTriage ? "" : VIEWER_CANT_CREATE_ALERTS}
                  arrow
                >
                  <span>
                    <Button
                      size="small"
                      variant="outlined"
                      onClick={openAlertsSetup}
                      disabled={!canTriage}
                      endIcon={
                        <Iconify icon="solar:arrow-right-linear" width={12} />
                      }
                      sx={{
                        borderColor: "status.warning.border",
                        color: "text.primary",
                        bgcolor: "background.paper",
                        whiteSpace: "nowrap",
                      }}
                    >
                      Set up Slack / email alert
                    </Button>
                  </span>
                </Tooltip>
                <IconButton
                  size="small"
                  aria-label="Dismiss alert setup notice"
                  onClick={() => setAlertBannerDismissed(true)}
                  sx={{ color: "text.secondary" }}
                >
                  <Iconify icon="solar:close-linear" width={13} />
                </IconButton>
              </Stack>
            </Stack>
          )}

        {/* Unified single-row Filter + Queue SegmentedTabs toolbar */}
        <ErrorFeedFilters
          selected={selected}
          onClearSelection={handleClearSelection}
          projectOptions={projectOptions}
          stats={stats.data}
          canTriage={canTriage}
        />

        {/* Table */}
        <ErrorFeedTable
          rows={rows}
          totalCount={totalCount}
          isLoading={
            feed.isLoading || (checkScanStatus && scanStatus.isLoading)
          }
          pageState={pageState}
          scanEmptyState={scanEmptyState}
          onConfigureProject={setConfigureProjectId}
          onRetry={handleRetry}
          selected={selected}
          onSelect={handleSelect}
          onSelectAll={handleSelectAll}
          canTriage={canTriage}
        />
      </Box>
    </Box>
  );
}
