import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import Skeleton from "@mui/material/Skeleton";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";
import { useTheme } from "@mui/material/styles";
import Chart from "react-apexcharts";

import { GatewayEmptyState, GatewayGrid } from "../components/frame";
import StackedRowCards from "../components/StackedRowCards";
import useCardLayout from "../components/useCardLayout";
import StackedCardsSkeleton from "../components/StackedCardsSkeleton";
import { ruleLabel } from "./catalog/rule-model";
import { useGuardrailKpis } from "./hooks/useGuardrailKpis";
import StatStrip from "./rules/StatStrip";
import RangeToggle from "../components/RangeToggle";
import { GUARDRAILS_OFF_TITLE } from "../utils/guardrailPipeline";
import { useGuardrailsOff } from "./hooks/useGuardrailsOff";
import {
  bucketTime,
  localTimeAxis,
  localTimeTooltip,
  zoneNote,
} from "../utils/timeZone";
import { countAxisLabel } from "../analytics/axisLabels";
import { formatPercent } from "../utils/formatters";
import { hasPositivePoint, isolatedPointMarkers } from "../utils/chartMarkers";

const RANGES = [
  // Labelled as the Analytics page's ranges (analytics/analyticsRange.js).
  { value: "24h", label: "24h", title: "Last 24 hours", hours: 24 },
  { value: "7d", label: "7d", title: "Last 7 days", hours: 24 * 7 },
  { value: "30d", label: "30d", title: "Last 30 days", hours: 24 * 30 },
];

// How each total is counted, shown on its label.
const KPI_TIPS = {
  Matched: "Requests with at least one match, as the chart counts them.",
  "Rule blocks":
    "Rule results, as the table counts them. One request can match more than one rule.",
  "Rule warnings":
    "Rule results, as the table counts them. One request can match more than one rule.",
};

function windowFor(range) {
  const end = new Date();
  end.setSeconds(0, 0);
  const start = new Date(end.getTime() - range.hours * 3600 * 1000);
  return { start: start.toISOString(), end: end.toISOString() };
}

const RULE_COLUMNS = [
  {
    field: "label",
    headerName: "Rule",
    minWidth: 200,
    flex: 2,
  },
  {
    field: "triggers",
    headerName: "Matches",
    minWidth: 110,
    flex: 0,
    width: 120,
    type: "rightAligned",
  },
  {
    field: "blocked",
    headerName: "Blocked",
    minWidth: 110,
    flex: 0,
    width: 120,
    type: "rightAligned",
  },
  {
    field: "warned",
    headerName: "Warned",
    minWidth: 110,
    flex: 0,
    width: 120,
    type: "rightAligned",
  },
  {
    field: "share",
    headerName: "Share of matches",
    valueFormatter: ({ value }) => formatPercent(value),
    minWidth: 160,
    flex: 0,
    width: 190,
    type: "rightAligned",
  },
];

/**
 * What the org's guardrails matched over a window: a strip of totals, matches
 * over time and the rules ranked. The gateway does not time a check, so there
 * is no latency here; the trends endpoint returns matches per bucket only, so
 * that is the one series charted.
 */
const GuardrailAnalyticsTab = ({ gatewayId }) => {
  // No check runs on a gateway with guardrails off, so nothing is matched.
  const off = useGuardrailsOff(gatewayId);
  const stacked = useCardLayout();
  const theme = useTheme();
  const [rangeId, setRangeId] = useState("7d");
  const range = RANGES.find((item) => item.value === rangeId);
  const params = useMemo(() => windowFor(range), [range]);
  const granularity = range.hours <= 24 ? "hour" : "day";
  // The strip's totals, read as the Rules tab reads them.
  // The overview's failure has its own warning above the strip.
  const kpis = useGuardrailKpis({ ...params, granularity, failureShown: true });
  const { overview, rules, trends } = kpis;

  const rows = useMemo(() => {
    const list = Array.isArray(rules.data) ? rules.data : [];
    const total = list.reduce(
      (sum, r) => sum + Number(r.trigger_count || 0),
      0,
    );
    return list.map((r) => {
      const name = r.rule || r.name;
      const triggers = Number(r.trigger_count || 0);
      return {
        id: name,
        // Named as the Rules and Logs tabs name it (one rule, one name).
        label: ruleLabel(name),
        triggers,
        blocked: Number(r.block_count || 0),
        warned: Number(r.warn_count || 0),
        share: total > 0 ? (triggers / total) * 100 : 0,
      };
    });
  }, [rules.data]);

  const series = useMemo(
    () => (Array.isArray(trends.data?.series) ? trends.data.series : []),
    [trends.data],
  );
  const chartSeries = useMemo(
    () => [
      {
        name: "Matches",
        data: series.map((point) => Number(point.trigger_count) || 0),
      },
    ],
    [series],
  );
  const rulesMatched = rows.some((row) => row.triggers > 0);
  // Day buckets read in the zone the API cut them in.
  const { day, utc } = bucketTime(granularity, trends.data);
  const chartOptions = useMemo(
    () => ({
      chart: {
        id: "guardrail-matches",
        toolbar: { show: false },
        zoom: { enabled: false },
        fontFamily: theme.typography.fontFamily,
        background: "transparent",
      },
      theme: { mode: theme.palette.mode },
      xaxis: localTimeAxis({
        color: theme.palette.text.secondary,
        fontSize: `${theme.typography.s3?.fontSize ?? 11}px`,
        utc,
        categories: series.map((point) => point.timestamp || point.bucket),
      }),
      yaxis: {
        min: 0,
        forceNiceScale: true,
        labels: {
          formatter: (val) => countAxisLabel(val),
          style: {
            colors: theme.palette.text.secondary,
            fontSize: `${theme.typography.s3?.fontSize ?? 11}px`,
          },
        },
      },
      stroke: { curve: "straight", width: 2 },
      fill: { type: "solid", opacity: 0.08 },
      dataLabels: { enabled: false },
      colors: [theme.palette.primary.main],
      markers: isolatedPointMarkers(
        chartSeries,
        [theme.palette.primary.main],
        theme.palette.background.paper,
      ),
      tooltip: {
        theme: theme.palette.mode,
        x: localTimeTooltip({ day, utc }),
      },
      grid: { borderColor: theme.palette.divider, strokeDashArray: 3 },
      legend: { show: false },
    }),
    [series, chartSeries, theme, day, utc],
  );

  const hasHistory =
    Number(overview.data?.total_requests || 0) > 0 ||
    rows.some((row) => row.triggers > 0) ||
    series.some((point) => Number(point.trigger_count || 0) > 0);
  const allLoaded = [overview, rules, trends].every(
    (query) => !query.isLoading && !query.isError && query.data != null,
  );
  if (off && !hasHistory && allLoaded) {
    return (
      <Box>
        <RangeToggle value={rangeId} options={RANGES} onChange={setRangeId} />
        <GatewayEmptyState
          icon="analytics"
          title={GUARDRAILS_OFF_TITLE}
          description="No check runs now. No historical matches are recorded in this window."
        />
      </Box>
    );
  }

  if (overview.isError && rules.isError && trends.isError) {
    return (
      <GatewayEmptyState
        variant="error"
        icon="analytics"
        title="Guardrail analytics could not be loaded"
        description="The analytics service did not answer. Your rules are unaffected."
        actionLabel="Try again"
        onAction={() => {
          overview.refetch();
          rules.refetch();
          trends.refetch();
        }}
      />
    );
  }

  const o = overview.data || {};
  const quiet =
    allLoaded &&
    !hasHistory &&
    o.total_requests != null &&
    Number(o.total_requests) === 0;

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
      <RangeToggle value={rangeId} options={RANGES} onChange={setRangeId} />

      {overview.isError && (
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
          The overview could not be loaded. Other results remain available.
        </Alert>
      )}
      <StatStrip
        label={range.title}
        loading={overview.isLoading}
        items={kpis.items.map((item) => ({
          ...item,
          tooltip: KPI_TIPS[item.label],
        }))}
      />

      {quiet ? (
        <GatewayEmptyState
          icon="analytics"
          title="No requests in this window"
          description="Matches appear here once requests go through the gateway."
        />
      ) : (
        <>
          <Section
            component="section"
            aria-label="Matches over time"
            variant="panel"
            title="Matches over time"
            description={zoneNote({ utcDays: utc })}
          >
            {trends.isLoading ? (
              <Skeleton variant="rounded" height={240} sx={{ mt: 1 }} />
            ) : trends.isError ? (
              <Alert
                severity="warning"
                action={
                  <Button
                    variant="outlined"
                    color="inherit"
                    onClick={() => trends.refetch()}
                  >
                    Try again
                  </Button>
                }
              >
                The trend could not be loaded.
              </Alert>
            ) : series.length === 0 ||
              (!rulesMatched && !hasPositivePoint(chartSeries)) ? (
              <Typography
                typography="s2"
                color="text.secondary"
                sx={{ py: 4, textAlign: "center" }}
              >
                {rulesMatched
                  ? "The matches below have no history over time."
                  : "No matches in this window."}
              </Typography>
            ) : (
              <Chart
                options={chartOptions}
                series={chartSeries}
                type="area"
                height={240}
              />
            )}
          </Section>

          <Typography component="h2" typography="m3">
            Rules by matches
          </Typography>
          {rules.isError ? (
            <Alert
              severity="warning"
              action={
                <Button
                  variant="outlined"
                  color="inherit"
                  onClick={() => rules.refetch()}
                >
                  Try again
                </Button>
              }
            >
              Rule matches could not be loaded.
            </Alert>
          ) : stacked && rules.isLoading ? (
            <StackedCardsSkeleton />
          ) : stacked && rows.length > 0 ? (
            <StackedRowCards
              aria-label="Rules by matches"
              rows={rows}
              getId={(row) => row.id}
              renderTitle={(row) => row.label}
              renderMeta={(row) => [
                `Matches ${row.triggers}`,
                `Blocked ${row.blocked} · Warned ${row.warned}`,
                `Share of matches ${row.share.toFixed(1)}%`,
              ]}
            />
          ) : (
            <GatewayGrid
              rowData={rules.isLoading ? undefined : rows}
              loading={rules.isLoading}
              columnDefs={RULE_COLUMNS}
              getRowId={(p) => p.data.id}
              stateKey="gateway-guardrail-analytics-rules"
              height="auto"
              domLayout="autoHeight"
              emptyState={{
                icon: "guardrails",
                title: "No rule matched in this window",
                description: "Rules appear here when a request matches one.",
              }}
            />
          )}
        </>
      )}
    </Box>
  );
};

GuardrailAnalyticsTab.propTypes = {
  gatewayId: PropTypes.string,
};

export default GuardrailAnalyticsTab;
