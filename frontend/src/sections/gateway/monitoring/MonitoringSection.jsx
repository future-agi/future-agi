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
import ButtonBase from "@mui/material/ButtonBase";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { useGatewayContext } from "../context/useGatewayContext";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { useProviderHealth } from "../providers/hooks/useGatewayConfig";
import {
  GatewayEmptyState,
  GatewayGrid,
  GatewayPageFrame,
} from "../components/frame";
import { formatMs } from "../logs/logStatus";
import CostTotal from "../components/CostTotal";
import { overviewCost, perRequest, val } from "../utils/analyticsHelpers";
import { EMPTY } from "../utils/formatters";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import ProviderCards from "./ProviderCards";
import { providerDisplayName } from "../providers/providerDisplayName";
import { GatewayIcon } from "../shell/gateway-icons";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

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

function Metric({ label, value, href, loading }) {
  return (
    <Box component="li" sx={{ minWidth: 0 }}>
      <ButtonBase
        component={RouterLink}
        href={href}
        sx={{
          width: "100%",
          display: "block",
          textAlign: "left",
          p: 1.25,
          borderRadius: 0.5,
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Typography
          component="span"
          typography="s3"
          color="text.secondary"
          sx={{ display: "block" }}
        >
          {label}
        </Typography>
        {loading ? (
          <Skeleton width="60%" height={24} />
        ) : (
          <Typography
            component="span"
            typography="m3"
            sx={{ display: "block", fontVariantNumeric: "tabular-nums" }}
          >
            {value}
          </Typography>
        )}
      </ButtonBase>
    </Box>
  );
}

Metric.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node,
  href: PropTypes.string.isRequired,
  loading: PropTypes.bool,
};

function ErrorRate({ value }) {
  const n = Number(value);
  // Not measured: the quiet dash, as the other columns show it.
  let color = value == null ? "text.tertiary" : "text.secondary";
  if (n > 10) color = "error.main";
  else if (n > 2) color = "warning.main";
  return (
    <Box component="span" sx={{ color }}>
      {pct(value)}
    </Box>
  );
}

ErrorRate.propTypes = { value: PropTypes.any };

// The row title: the brand name, centred in the row; a renamed provider
// adds its saved ID on a second line.
function ProviderName({ data }) {
  const name = providerDisplayName(data);
  return (
    <Box
      sx={{
        minWidth: 0,
        height: "100%",
        display: "flex",
        flexDirection: "column",
        justifyContent: "center",
      }}
    >
      <Typography
        typography="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
        noWrap
      >
        {name}
      </Typography>
      {renamed(data) && (
        <Typography typography="s3" color="text.tertiary" noWrap>
          {data.name}
        </Typography>
      )}
    </Box>
  );
}

const renamed = (data) =>
  Boolean(data.display_name) &&
  data.display_name !== data.name &&
  data.display_name !== providerDisplayName({ name: data.name });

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
    valueGetter: ({ data }) => providerDisplayName(data),
    cellRenderer: ProviderName,
  },
  {
    field: "api_format",
    headerName: "API format",
    minWidth: 140,
    flex: 0.6,
    valueFormatter: ({ value }) =>
      value ? providerDisplayName({ name: value }) : EMPTY,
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
    cellRenderer: ({ value }) => <ErrorRate value={value} />,
  },
].map((column) =>
  // Numbers line up on the right, in tabular figures.
  column.colId === "provider" || column.field === "api_format"
    ? column
    : { ...column, type: "rightAligned" },
);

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
  // One line per row unless a renamed provider shows its ID beneath.
  const providerRowHeight = providers.some(renamed)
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
          startIcon={<GatewayIcon name="refresh" size={16} />}
          onClick={refresh}
          disabled={overview.isFetching || health.isFetching}
          sx={{ height: 32, whiteSpace: "nowrap" }}
        >
          Refresh
        </Button>
      }
    >
      {/* One quiet line: the window and when it was last read. */}
      <Typography
        typography="s2"
        color="text.tertiary"
        sx={{ overflowWrap: "anywhere" }}
      >
        {formatEventRange(range.start, range.end)}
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
      {overview.error && retainedOverview && (
        <Alert
          severity="warning"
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
        <GatewayEmptyState
          icon="alertCircle"
          title="The last 24 hours could not be loaded"
          description={
            overview.error.message || "The gateway API did not answer."
          }
          actionLabel="Try again"
          onAction={() => overview.refetch?.()}
        />
      ) : (
        <Box
          component="ul"
          aria-label="Last 24 hours"
          sx={{
            m: 0,
            p: 0.5,
            listStyle: "none",
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              sm: "repeat(3, minmax(0, 1fr))",
              md: "repeat(5, minmax(0, 1fr))",
            },
            gap: 0.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          {METRICS.map((m) => (
            <Metric
              key={m.key}
              label={m.label}
              value={
                m.render
                  ? m.render(overview.data)
                  : m.format(
                      m.measured
                        ? perRequest(
                            overview.data?.total_requests,
                            val(overview.data?.[m.key]),
                          )
                        : val(overview.data?.[m.key]),
                    )
              }
              href={analyticsTab(
                m.tab,
                overview.error && lastOverview.current.gatewayId === gatewayId
                  ? lastOverview.current.range
                  : range,
              )}
              loading={overview.isLoading || overview.isPlaceholderData}
            />
          ))}
        </Box>
      )}

      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "baseline",
          justifyContent: "space-between",
          gap: 1,
          mt: 1,
        }}
      >
        <Typography
          component="h2"
          typography="s1"
          fontWeight="fontWeightMedium"
        >
          Your own provider keys
        </Typography>
        {/* The rows are the organization's own provider keys; the totals
            above count every request, managed credit included. */}
        <Typography typography="s2" color="text.tertiary">
          {managedOffered
            ? "Managed-credit requests count in the totals above · "
            : ""}
          <span aria-label="Provider freshness">
            <AnalyticsReadLabel short query={health} />
          </span>
        </Typography>
      </Box>
      {health.isFetching && (
        <Typography role="status" typography="s2">
          Updating providers…
        </Typography>
      )}
      {health.error ? (
        <GatewayEmptyState
          icon="alertCircle"
          title="Providers could not be loaded"
          description="Try again to load your providers and their traffic for the last 24 hours."
          actionLabel="Try again"
          onAction={() => health.refetch?.()}
        />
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
              4 +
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
    </GatewayPageFrame>
  );
}
