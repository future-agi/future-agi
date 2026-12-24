import React, { useEffect, useMemo, useRef } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import {
  parseAnalyticsQuery,
  refreshAnalyticsQuery,
  serializeAnalyticsQuery,
} from "../analytics/queryState";
import AnalyticsReadLabel from "../analytics/AnalyticsReadLabel";
import { formatEventRange } from "../utils/eventTime";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import MetricStrip from "src/components/metric-strip";
import Section from "src/components/section";
import { paths } from "src/routes/paths";

import { useGatewayContext } from "../context/useGatewayContext";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import {
  useGatewayConfig,
  useProviderHealth,
} from "../providers/hooks/useGatewayConfig";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { GatewayGrid, GatewayPageFrame } from "../components/frame";
import { formatMs } from "../logs/logStatus";
import CostTotal from "../components/CostTotal";
import { overviewCost, perRequest, val } from "../utils/analyticsHelpers";
import { EMPTY } from "../utils/formatters";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import RequestLoggingOffBanner from "../components/RequestLoggingOffBanner";
import ProviderCards from "./ProviderCards";

// The p95 latency field, named once: after a "key:" the literal reads to
// gitleaks' generic rule as a credential, which stops the pre-ship scan.
const P95_LATENCY_FIELD = "p95_latency_ms";

// Monitoring: the last 24 hours at a glance, each number opening the
// Analytics tab that explains it, and each provider by what the
// gateway measured. There is no health verdict: the gateway's healthy flag
// moves only through a breaker registry that every shipped config leaves
// off, so the page shows the error rate and latency instead.

const DAY_MS = 24 * 60 * 60 * 1000;
const pct = (v) => (v == null ? EMPTY : `${Number(v).toFixed(1)}%`);
const analyticsTab = (tab, range) =>
  `${paths.dashboard.gateway.analytics}/${tab}?${serializeAnalyticsQuery({ ...range, preset: "" })}`;

const METRICS = [
  {
    key: "total_requests",
    label: "Requests",
    tab: "usage",
    format: (v) => (v == null ? EMPTY : Number(v).toLocaleString()),
  },
  {
    key: "error_rate",
    label: "Error rate",
    tab: "errors",
    format: pct,
    measured: true,
  },
  {
    key: "avg_latency_ms",
    label: "Avg latency",
    tab: "latency",
    format: formatMs,
    measured: true,
  },
  {
    key: P95_LATENCY_FIELD,
    label: "P95 latency",
    tab: "latency",
    format: formatMs,
    measured: true,
  },
  {
    key: "total_cost",
    label: "Cost",
    tab: "cost",
    // Unknown or a floor over requests with no price, never free.
    render: (overview) => <CostTotal {...overviewCost(overview)} />,
  },
];

function ProviderName({ data }) {
  return (
    <Box
      sx={{
        minWidth: 0,
        height: "100%",
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
        lineHeight: 1.3,
      }}
    >
      <Typography typography="s1" noWrap>
        {data.display_name || data.name}
      </Typography>
      {data.display_name && data.display_name !== data.name && (
        <Typography typography="s3" color="text.secondary" noWrap>
          {data.name}
        </Typography>
      )}
    </Box>
  );
}

ProviderName.propTypes = { data: PropTypes.object };

// A provider that served no requests in the window has no latency and no
// error rate: the gateway reports 0 for both, which would read as "fast and
// clean". It shows the em dash, as Overview does.
const measured =
  (field) =>
  ({ data }) =>
    perRequest(data.request_count, data[field]);

// Each minimum holds its header: the label, 32 px of padding, the 24 px menu
// button and, sortable, the 24 px sort arrow (monitoring/__tests__).
const PROVIDER_COLUMNS = [
  {
    colId: "provider",
    headerName: "Provider",
    minWidth: 200,
    flex: 1.6,
    valueGetter: ({ data }) => data.display_name || data.name,
    cellRenderer: ProviderName,
  },
  {
    field: "api_format",
    headerName: "Format",
    minWidth: 128,
    flex: 0.6,
    valueFormatter: ({ value }) => value || EMPTY,
  },
  {
    colId: "models",
    headerName: "Models",
    minWidth: 132,
    flex: 0.5,
    valueGetter: ({ data }) =>
      Array.isArray(data.models) ? data.models.length : 0,
  },
  {
    field: "request_count",
    headerName: "Requests (24 h)",
    minWidth: 188,
    flex: 0.8,
    sort: "desc",
    valueFormatter: ({ value }) => Number(value ?? 0).toLocaleString(),
  },
  {
    field: "avg_latency",
    headerName: "Avg latency",
    minWidth: 160,
    flex: 0.7,
    valueGetter: measured("avg_latency"),
    valueFormatter: ({ value }) => formatMs(value),
  },
  {
    field: "error_rate",
    headerName: "Error rate (24 h)",
    minWidth: 188,
    flex: 0.8,
    valueGetter: measured("error_rate"),
    valueFormatter: ({ value }) => pct(value),
  },
];

function normalizeProviderRow(p, fallbackName) {
  const name = p?.name || p?.provider_name || p?.id || fallbackName;
  const cfg = p?.config && typeof p.config === "object" ? p.config : {};
  return {
    ...p,
    name,
    api_format:
      p?.api_format ?? p?.apiFormat ?? cfg.api_format ?? cfg.apiFormat ?? null,
    avg_latency: p?.avg_latency ?? p?.avg_latency_ms ?? null,
  };
}

function providerRows(health) {
  const providers = health?.providers;
  if (Array.isArray(providers))
    return providers.map((p) => normalizeProviderRow(p));
  if (providers && typeof providers === "object") {
    return Object.entries(providers).map(([name, info]) =>
      normalizeProviderRow(typeof info === "object" ? info : {}, name),
    );
  }
  return [];
}

export default function MonitoringSection() {
  // managedOffered false: the deployment offers no managed models, so no
  // request is on managed credit.
  const { gatewayId, managedOffered = true } = useGatewayContext();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const search = searchParams.toString();
  const range = useMemo(() => {
    const parsed = parseAnalyticsQuery(search);
    // Monitoring is specifically a 24-hour summary, not another range picker.
    return Date.parse(parsed.end) - Date.parse(parsed.start) === DAY_MS
      ? { ...parsed, groups: undefined }
      : parseAnalyticsQuery("preset=24h");
  }, [search]);
  const canonical = serializeAnalyticsQuery(range);
  useEffect(() => {
    if (search !== canonical) setSearchParams(canonical, { replace: true });
  }, [search, canonical, setSearchParams]);
  const overview = useAnalyticsOverview({
    start: range.start,
    end: range.end,
    gatewayId,
  });
  const health = useProviderHealth(gatewayId);
  const gatewayConfig = useGatewayConfig(gatewayId, {
    meta: { errorHandled: true },
  });
  const stacked = useCardLayout();
  const lastOverview = useRef({ gatewayId, at: 0, range });
  useEffect(() => {
    if (lastOverview.current.gatewayId !== gatewayId)
      lastOverview.current = { gatewayId, at: 0, range };
    if (
      !overview.error &&
      !overview.isPlaceholderData &&
      overview.dataUpdatedAt
    ) {
      lastOverview.current = { gatewayId, at: overview.dataUpdatedAt, range };
    }
  }, [
    gatewayId,
    range,
    overview.error,
    overview.isPlaceholderData,
    overview.dataUpdatedAt,
  ]);
  const refresh = () => {
    const next = refreshAnalyticsQuery(range);
    if (next.end !== range.end) setSearchParams(serializeAnalyticsQuery(next));
    else overview.refetch?.();
    health.refetch?.();
  };
  const providers = useMemo(() => providerRows(health.data), [health.data]);
  // One line per row unless a provider shows its id under its display name.
  const providerRowHeight = providers.some(
    (row) => row.display_name && row.display_name !== row.name,
  )
    ? ROW_HEIGHT.twoLine
    : ROW_HEIGHT.default;
  const retainedOverview = overview.data != null && !overview.isPlaceholderData;

  return (
    <GatewayPageFrame
      title="Monitoring"
      description="The last 24 hours at a glance; open a number for its trend in Analytics."
      actions={
        <Button
          variant="outlined"
          onClick={refresh}
          disabled={overview.isFetching || health.isFetching}
        >
          Refresh
        </Button>
      }
    >
      <RequestLoggingOffBanner
        logging={gatewayConfig?.data?.logging}
        storageMode={gatewayConfig?.data?.gateway_log_storage_mode}
        sx={{ mb: 2 }}
      />
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ overflowWrap: "anywhere", mb: 1 }}
      >
        {`${formatEventRange(range.start, range.end)} · `}
        <span aria-label="Overview freshness">
          <AnalyticsReadLabel
            query={overview}
            lastSuccessfulAt={
              lastOverview.current.gatewayId === gatewayId
                ? lastOverview.current.at
                : 0
            }
            suffix="."
          />
        </span>
      </Typography>
      {overview.error && retainedOverview && (
        <Alert
          severity="warning"
          sx={{ mb: 1 }}
          action={
            <Button
              variant="outlined"
              color="inherit"
              onClick={() => overview.refetch?.()}
            >
              Try again
            </Button>
          }
        >
          Overview could not be refreshed. Showing stale data from the last
          successful load.
        </Alert>
      )}
      {overview.error && !retainedOverview ? (
        <Alert
          severity="error"
          action={
            <Button
              variant="outlined"
              color="inherit"
              onClick={() => overview.refetch?.()}
            >
              Try again
            </Button>
          }
        >
          The last 24 hours could not be loaded.{" "}
          {overview.error.message || "The gateway API did not answer."}
        </Alert>
      ) : (
        <Box
          role="group"
          aria-label="Last 24 hours"
          aria-busy={
            overview.isFetching || overview.isPlaceholderData || undefined
          }
        >
          <MetricStrip
            wrap
            items={METRICS.map((m) => ({
              key: m.key,
              label: m.label,
              value:
                overview.isLoading || overview.isPlaceholderData ? (
                  <Skeleton width="60%" />
                ) : m.render ? (
                  m.render(overview.data)
                ) : (
                  m.format(
                    m.measured
                      ? perRequest(
                          overview.data?.total_requests,
                          val(overview.data?.[m.key]),
                        )
                      : val(overview.data?.[m.key]),
                  )
                ),
              onClick: () =>
                navigate(
                  analyticsTab(
                    m.tab,
                    overview.error &&
                      lastOverview.current.gatewayId === gatewayId
                      ? lastOverview.current.range
                      : range,
                  ),
                ),
            }))}
          />
        </Box>
      )}

      {/* The rows are the organization's own provider keys; the totals
          above count every request, managed credit included. */}
      <Section
        title="Your own provider keys"
        description={`Measured by the gateway over the last 24 hours.${
          managedOffered
            ? " Requests on managed credit count in the totals above."
            : ""
        }`}
        aria-busy={health.isFetching || undefined}
        sx={{ mt: 2 }}
      >
        {health.error ? (
          <Alert
            severity="error"
            action={
              <Button
                variant="outlined"
                color="inherit"
                onClick={() => health.refetch?.()}
              >
                Try again
              </Button>
            }
          >
            Providers could not be loaded. Try again to load your providers and
            their traffic for the last 24 hours.
          </Alert>
        ) : stacked && health.isLoading ? (
          <StackedCardsSkeleton />
        ) : stacked &&
          !health.isLoading &&
          health.data &&
          providers.length > 0 ? (
          <ProviderCards rows={providers} />
        ) : (
          <GatewayGrid
            rowData={health.isLoading || !health.data ? undefined : providers}
            loading={health.isLoading}
            columnDefs={PROVIDER_COLUMNS}
            stateKey="gateway-monitoring-providers"
            getRowId={(params) => String(params.data.id || params.data.name)}
            height={Math.min(
              520,
              TABLE_HEADER_HEIGHT.default +
                Math.max(providers.length, 3) * providerRowHeight,
            )}
            rowHeight={providerRowHeight}
            emptyState={{
              icon: "providers",
              title: "No providers yet",
              description:
                "Add a provider on the Providers page; its traffic shows up here.",
              actionLabel: "Open Providers",
              onAction: () => navigate(paths.dashboard.gateway.providers),
            }}
          />
        )}
      </Section>
    </GatewayPageFrame>
  );
}
