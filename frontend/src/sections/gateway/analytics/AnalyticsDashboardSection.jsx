import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Link, Tab, Typography } from "@mui/material";
import {
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { useIsFetching, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { CustomTabs } from "src/components/tabs/tabs";

import { useGatewayContext } from "../context/useGatewayContext";
import { GatewayEmptyState, GatewayPageFrame } from "../components/frame";
import AnalyticsKpis from "./AnalyticsKpis";
import { AnalyticsPageErrorContext } from "./analyticsPageError";
import UsageCharts from "./UsageCharts";
import RangeMenu from "../components/RangeMenu";
import { GatewayIcon } from "../shell/gateway-icons";
import CustomAnalyticsRangeDialog from "./CustomAnalyticsRangeDialog";
import CostAnalytics from "./CostAnalytics";
import LatencyAnalytics from "./LatencyAnalytics";
import ErrorAnalytics from "./ErrorAnalytics";
import ModelComparison from "./ModelComparison";
import { useAnalyticsOverview } from "./hooks/useAnalyticsOverview";
import { ANALYTICS_RANGES, rangeWindow } from "./analyticsRange";
import {
  parseAnalyticsQuery,
  refreshAnalyticsQuery,
  serializeAnalyticsQuery,
} from "./queryState";
import AnalyticsReadLabel from "./AnalyticsReadLabel";
import EventRangeTimes from "./EventRangeTimes";
import { zoneNote } from "../utils/timeZone";
import { useGatewayConfig } from "../providers/hooks/useGatewayConfig";
import { useMCPStatus } from "../mcp/hooks/useMCPConfig";
import { toolCallFeatures } from "../mcp/hooks/useMCPToolCallFeatures";
import { isMCPRuntimeOff } from "../mcp/hooks/mcpRuntimeState";
import { sectionEnforcement } from "../settings/sectionEnforcement";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";

// The header's buttons: Request Logs' outlined 32 px shape.
const HEADER_BUTTON_SX = { whiteSpace: "nowrap", flexShrink: 0, height: 32 };
const presetRange = (preset) =>
  ANALYTICS_RANGES.find((range) => range.value === preset) || {};
const RANGE_OPTIONS = ANALYTICS_RANGES.map(({ value, period }) => ({
  value,
  label: `Last ${period}`,
}));

const TABS = [
  { slug: "usage", label: "Usage" },
  { slug: "cost", label: "Cost" },
  { slug: "latency", label: "Latency" },
  { slug: "errors", label: "Errors" },
  { slug: "models", label: "Models" },
];
const PANELS = {
  usage: UsageCharts,
  cost: CostAnalytics,
  latency: LatencyAnalytics,
  errors: ErrorAnalytics,
  models: ModelComparison,
};
const MCP_TOOL_CALLS_HREF = `${paths.dashboard.gateway.mcp}?tab=calls`;

// Why the page could not be read, in words: never axios' "Network Error".
function loadErrorReason(error) {
  const status = error?.response?.status;
  if (!status) {
    return "The gateway did not answer. Check your connection, then try again.";
  }
  if (status === 403) {
    return "You don't have access to this gateway's analytics.";
  }
  return "The gateway could not read analytics for this range. Try again in a moment.";
}

export default function AnalyticsDashboardSection({
  gatewayId: gatewayIdProp,
} = {}) {
  const { gatewayId: ctxGatewayId } = useGatewayContext();
  const gatewayId = gatewayIdProp || ctxGatewayId;
  const { tab } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const active = TABS.some((t) => t.slug === tab) ? tab : "usage";
  const search = searchParams.toString();
  // Only a new URL resolves an absent/invalid window. Canonicalizing once
  // preserves its clock sample across rerenders, tabs, reload and history.
  const state = useMemo(() => parseAnalyticsQuery(search), [search]);
  const canonical = serializeAnalyticsQuery(state);
  const { start, end, granularity } = state;
  const [customOpen, setCustomOpen] = useState(false);
  useEffect(() => {
    if (search !== canonical) setSearchParams(canonical, { replace: true });
  }, [search, canonical, setSearchParams]);

  const overview = useAnalyticsOverview({ start, end, gatewayId });
  const lastOverview = useRef({ gatewayId, at: 0 });
  useEffect(() => {
    if (lastOverview.current.gatewayId !== gatewayId)
      lastOverview.current = { gatewayId, at: 0 };
    if (
      !overview.error &&
      !overview.isPlaceholderData &&
      overview.dataUpdatedAt
    ) {
      lastOverview.current = { gatewayId, at: overview.dataUpdatedAt };
    }
  }, [
    gatewayId,
    overview.error,
    overview.isPlaceholderData,
    overview.dataUpdatedAt,
  ]);
  const panelQuery = (query) => {
    const [domain, name, params] = query.queryKey;
    return (
      domain === "analytics" &&
      name === active &&
      params?.start === start &&
      params?.end === end &&
      (params?.gateway_id || null) === (gatewayId || null)
    );
  };
  const panelFetching = useIsFetching({ predicate: panelQuery }) > 0;
  const gatewayConfig = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const cacheOff =
    sectionEnforcement(gatewayConfig, "cache") === "not_enforced";
  // Only link to MCP > Tool calls when the tool-call explorer is available.
  const mcpStatus = useMCPStatus(gatewayId);
  const toolCallsAvailable =
    Boolean(gatewayId) &&
    !isMCPRuntimeOff(mcpStatus.data) &&
    toolCallFeatures(mcpStatus).explorer;

  const refresh = () => {
    const next = refreshAnalyticsQuery(state);
    if (next.start !== start || next.end !== end) {
      // New query keys perform the reads. Never also refetch the old window.
      setSearchParams(serializeAnalyticsQuery(next));
    } else {
      overview.refetch();
      queryClient.refetchQueries({ type: "active", predicate: panelQuery });
    }
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(
        `${window.location.origin}${location.pathname}?${canonical}`,
      );
      enqueueSnackbar("View link copied", { variant: "success" });
    } catch {
      enqueueSnackbar(
        "Could not copy the link. Copy the address from your browser.",
        { variant: "warning" },
      );
    }
  };
  const Panel = PANELS[active];
  const retainedOverview = overview.data != null && !overview.isPlaceholderData;
  // A first load that failed: one block for the page, whose Try again reads
  // the overview and the open panel again.
  const pageError = Boolean(overview.error) && !retainedOverview;
  const tryAgain = () => {
    overview.refetch();
    queryClient.refetchQueries({ type: "active", predicate: panelQuery });
  };

  return (
    <GatewayPageFrame
      title="Analytics"
      description={
        <>
          Cost, latency and errors over time, by model and provider.
          {toolCallsAvailable && (
            <>
              {" "}
              Every tool call is in{" "}
              <Link
                component={RouterLink}
                href={MCP_TOOL_CALLS_HREF}
                underline="hover"
              >
                MCP &gt; Tool calls
              </Link>
              .
            </>
          )}{" "}
          {zoneNote()}
        </>
      }
      actions={
        <>
          <RangeMenu
            label={
              state.preset
                ? `Last ${presetRange(state.preset).period}`
                : "Custom range"
            }
            options={RANGE_OPTIONS}
            value={state.preset}
            custom={!state.preset}
            onCustom={() => setCustomOpen(true)}
            onSelect={(preset) =>
              setSearchParams(
                serializeAnalyticsQuery({
                  ...state,
                  preset,
                  ...rangeWindow(preset),
                }),
              )
            }
          />
          <Button
            variant="outlined"
            startIcon={<GatewayIcon name="refresh" size={16} />}
            onClick={refresh}
            disabled={overview.isFetching || panelFetching}
            sx={HEADER_BUTTON_SX}
          >
            Refresh
          </Button>
          <Button
            variant="outlined"
            startIcon={<GatewayIcon name="copy" size={16} />}
            onClick={copy}
            sx={HEADER_BUTTON_SX}
          >
            Copy view link
          </Button>
        </>
      }
    >
      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        sx={{ mb: 2 }}
      />
      {customOpen && (
        <CustomAnalyticsRangeDialog
          start={start}
          end={end}
          onClose={() => setCustomOpen(false)}
          onApply={(bounds) => {
            setSearchParams(
              serializeAnalyticsQuery({ ...state, ...bounds, preset: "" }),
            );
            setCustomOpen(false);
          }}
        />
      )}
      {/* One quiet line: the window and when it was last read. */}
      <Typography
        typography="s2"
        color="text.tertiary"
        sx={{ overflowWrap: "anywhere" }}
      >
        <EventRangeTimes start={start} end={end} />
        {" · "}
        <span aria-label="Overview freshness">
          <AnalyticsReadLabel
            short
            query={overview}
            lastSuccessfulAt={
              lastOverview.current.gatewayId === gatewayId
                ? lastOverview.current.at
                : 0
            }
          />
        </span>
      </Typography>
      {(overview.isFetching || overview.isPlaceholderData) && (
        <Typography role="status" typography="s2">
          Updating overview…
        </Typography>
      )}
      {overview.error &&
        (retainedOverview ? (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                onClick={() => overview.refetch()}
              >
                Try again
              </Button>
            }
          >
            Overview could not be refreshed. Showing stale data from the last
            successful load.
          </Alert>
        ) : (
          <GatewayEmptyState
            icon="alertCircle"
            title="Analytics could not be loaded"
            description={loadErrorReason(overview.error)}
            actionLabel="Try again"
            actionDisabled={overview.isFetching}
            onAction={tryAgain}
          />
        ))}
      {(!overview.error || retainedOverview) && (
        <AnalyticsKpis
          overview={overview.data}
          cacheOff={cacheOff}
          loading={overview.isLoading || overview.isPlaceholderData}
          period={
            ANALYTICS_RANGES.find((r) => r.value === state.preset)?.period ||
            "selected period"
          }
        />
      )}
      <Box sx={{ borderBottom: 1, borderColor: "divider" }}>
        <CustomTabs
          value={active}
          onChange={(_event, slug) => {
            const root = paths.dashboard.gateway.analytics;
            navigate(
              `${slug === "usage" ? root : `${root}/${slug}`}?${canonical}`,
            );
          }}
          variant="scrollable"
          allowScrollButtonsMobile
          aria-label="Analytics views"
        >
          {TABS.map((t) => (
            <Tab key={t.slug} value={t.slug} label={t.label} />
          ))}
        </CustomTabs>
      </Box>
      {panelFetching && !["usage", "cost", "errors"].includes(active) && (
        <Typography role="status" typography="s2">
          Updating {TABS.find((t) => t.slug === active)?.label}…
        </Typography>
      )}
      <AnalyticsPageErrorContext.Provider value={pageError}>
        <Box sx={{ minWidth: 0 }}>
          <Panel
            start={start}
            end={end}
            granularity={granularity}
            gatewayId={gatewayId}
            cacheOff={cacheOff}
            groupBy={state.groups[active]}
            onGroupByChange={(groupBy) =>
              setSearchParams(
                serializeAnalyticsQuery({
                  ...state,
                  groups: { ...state.groups, [active]: groupBy },
                }),
              )
            }
          />
        </Box>
      </AnalyticsPageErrorContext.Provider>
    </GatewayPageFrame>
  );
}

AnalyticsDashboardSection.propTypes = { gatewayId: PropTypes.string };
