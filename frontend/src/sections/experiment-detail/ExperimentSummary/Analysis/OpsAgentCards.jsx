import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
  useMediaQuery,
} from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import DeltaBadge from "src/sections/common/Metrics/DeltaBadge";
import { formatValue } from "src/sections/common/Metrics/metricFormat";
import { fmtPrice } from "./summaryPrice";
import { summaryRunName } from "./summaryNames";
import { METRIC_COLS, TABLE_SX } from "./summaryStyles";
import AnalysisCard from "src/sections/common/Analysis/AnalysisCard";
import MiniHistogram from "src/sections/common/Analysis/MiniHistogram";

const tabular = { fontVariantNumeric: "tabular-nums" };
const tableSx = {
  "& td, & th": { typography: "s2", borderColor: "divider", py: 0.75 },
  "& th": {
    fontWeight: 600,
    color: "text.secondary",
    bgcolor: "background.neutral",
  },
};
// The Latency and price table shares the metric cards' fixed column grid and
// header style; its figures never wrap.
const opsTableSx = {
  ...TABLE_SX,
  "& td": { whiteSpace: "nowrap" },
};

// What each short form means, shown on hover next to the word form.
const HEADER_HINTS = {
  median: "p50: half of the rows are faster than this",
  p99: "p99: 99 of 100 rows are faster than this",
};
const HeaderLabel = ({ text, hint }) => (
  <CustomTooltip show title={hint}>
    <Box
      component="span"
      tabIndex={0}
      sx={{ textDecoration: "underline dotted", cursor: "help" }}
    >
      {text}
    </Box>
  </CustomTooltip>
);
HeaderLabel.propTypes = { text: PropTypes.string, hint: PropTypes.string };

// A value and its unit never part: `$0.04`, `1.5 s` and `1.5 / s` stay whole.
const nowrap = { whiteSpace: "nowrap" };

// Below 640 px the Latency and price table becomes one card per run, like the
// metric cards: the run's name, then each figure under its own label.
function OpsRunCards({ runs, colors, figures }) {
  return (
    <Stack
      component="ul"
      role="list"
      aria-label="Latency and price by run"
      spacing={1.5}
      sx={{ listStyle: "none", m: 0, p: 0 }}
    >
      {runs.map((run) => (
        <Box
          key={run.run_id}
          component="li"
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: "6px",
            p: 1.5,
            minWidth: 0,
          }}
        >
          <Typography typography="s2" fontWeight={600} component="div">
            <RunCell
              run={run}
              color={colors?.[run.run_id]}
              name={summaryRunName(run)}
            />
          </Typography>
          <Box
            component="dl"
            sx={{
              m: 0,
              mt: 1,
              display: "grid",
              gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
              columnGap: 2,
              rowGap: 1,
            }}
          >
            {figures.map(({ label, value, extra }) => (
              <Box key={label} sx={{ minWidth: 0 }}>
                <Typography
                  component="dt"
                  typography="s2"
                  color="text.secondary"
                >
                  {label}
                </Typography>
                <Box component="dd" sx={{ m: 0, ...tabular }}>
                  <Typography
                    component="span"
                    typography="s1"
                    fontWeight={600}
                    sx={{ ...nowrap, display: "block" }}
                  >
                    {value(run)}
                  </Typography>
                  {extra?.(run)}
                </Box>
              </Box>
            ))}
          </Box>
        </Box>
      ))}
    </Stack>
  );
}
OpsRunCards.propTypes = {
  runs: PropTypes.array.isRequired,
  colors: PropTypes.object,
  figures: PropTypes.array.isRequired,
};

const RunCell = ({ run, color, name }) => (
  <Stack direction="row" alignItems="center" gap={1} sx={{ minWidth: 0 }}>
    <Box
      component="span"
      aria-hidden
      style={{ backgroundColor: color?.solid }}
      sx={{
        width: 8,
        height: 8,
        borderRadius: "50%",
        flexShrink: 0,
        display: "inline-block",
      }}
    />
    <Box
      component="span"
      title={name ?? run.label}
      sx={{
        minWidth: 0,
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
      }}
    >
      {name ?? run.label}
    </Box>
  </Stack>
);
RunCell.propTypes = {
  run: PropTypes.object,
  color: PropTypes.object,
  name: PropTypes.string,
};

// A figure no run recorded reads in words, never as a bare dash.
const NOT_RECORDED = "Not recorded";
const MEDIAN_LATENCY = "Median latency (p50)";
const MEAN_LATENCY_DIFFERENCE = "Mean difference vs baseline";

/**
 * Ops card (PRODUCT-SPEC §3.13 M8.3): p50 / p99 latency, price per row, total
 * price and tokens per run with deltas vs the baseline run, and the latency
 * distribution.
 */
export function OpsCard({
  analysis,
  colors,
  baselineId,
  baselineLabel,
  bare = false,
}) {
  const phone = useMediaQuery("(max-width:639.95px)");
  const m = Object.fromEntries(analysis.metrics.map((x) => [x.key, x]));
  // The read does not say what an ops metric is in; its key does.
  const typed = (metric, output_type) => metric && { output_type, ...metric };
  const latency = typed(m["ops:latency"], "ms");
  const cost = typed(m["ops:cost"], "usd");
  const tokens = typed(m["ops:tokens"], "count");
  if (!latency && !cost && !tokens) return null;
  const stat = (metric, id) => metric?.per_run.find((p) => p.run_id === id);
  const vs = (metric, id) => metric?.vs_baseline.find((v) => v.run_id === id);
  const delta = (metric, id, opts = {}) => {
    const v = vs(metric, id);
    if (!v || id === baselineId) return null;
    return (
      <DeltaBadge
        def={metric}
        delta={v.delta}
        ci95={v.ci95}
        significant={v.significant}
        n={v.n_shared}
        vsLabel={baselineLabel}
        typography="s3"
        {...opts}
      />
    );
  };
  const cell = (metric, id, field = "value") => {
    const s = stat(metric, id);
    if (!s || !s.n || s[field] == null) return NOT_RECORDED;
    if (metric === cost) return fmtPrice(s[field]);
    return formatValue(metric, s[field], {
      agg: field === "value" ? "avg" : field,
    });
  };
  const latencyRuns = analysis.runs.filter((r) => stat(latency, r.run_id)?.n);
  const latencyHistogram = latency?.histogram;
  const showLatencyHistogram = latencyHistogram?.bins?.some((bin) =>
    latencyRuns.some(({ run_id }) => (bin.counts?.[run_id] ?? 0) > 0),
  );
  // One "n = 20" in the caption when every run has the same count; a run
  // whose count differs keeps its own n under its figure.
  const latencyNs = [
    ...new Set(latencyRuns.map((r) => stat(latency, r.run_id).n)),
  ];
  const sharedN = latencyNs.length === 1 ? latencyNs[0] : null;
  const ownN = (id) =>
    sharedN == null && stat(latency, id)?.n ? (
      <Typography
        data-testid="ops-latency-n"
        typography="s2"
        color="text.secondary"
      >
        {`n = ${stat(latency, id).n}`}
      </Typography>
    ) : null;
  const totalPrice = (run) =>
    run.cost_total != null ? fmtPrice(run.cost_total) : NOT_RECORDED;
  const priceGap = (run) =>
    run.cost_total == null && run.cost_n > 0 ? (
      <Typography typography="s2" color="text.secondary">
        {`price on ${run.cost_n} of ${run.cost_expected_n} rows`}
      </Typography>
    ) : null;
  const tokensPerRow = (id) =>
    stat(tokens, id)?.n
      ? Math.round(stat(tokens, id).value).toLocaleString()
      : NOT_RECORDED;
  // No run recorded tokens: the column and the row are left out.
  const showTokens = analysis.runs.some((r) => stat(tokens, r.run_id)?.n);
  const showLatencyDifference = latency?.vs_baseline.some((v) =>
    Number.isFinite(v.delta),
  );
  const figures = [
    {
      label: MEDIAN_LATENCY,
      hint: HEADER_HINTS.median,
      value: (run) => cell(latency, run.run_id, "p50"),
      extra: (run) => ownN(run.run_id),
    },
    {
      label: "99th percentile",
      hint: HEADER_HINTS.p99,
      value: (run) => cell(latency, run.run_id, "p99"),
    },
    ...(showLatencyDifference
      ? [
          {
            label: MEAN_LATENCY_DIFFERENCE,
            value: (run) =>
              run.run_id === baselineId
                ? "Baseline"
                : delta(latency, run.run_id) ?? NOT_RECORDED,
          },
        ]
      : []),
    {
      label: "Price / row",
      value: (run) => cell(cost, run.run_id),
      extra: (run) => delta(cost, run.run_id),
    },
    { label: "Total price", value: totalPrice, extra: priceGap },
    ...(showTokens
      ? [
          {
            label: "Tokens / row",
            value: (run) => tokensPerRow(run.run_id),
            extra: (run) => delta(tokens, run.run_id),
          },
        ]
      : []),
  ];
  return (
    <AnalysisCard
      id="metric-ops"
      ariaLabel="Latency and price"
      icon={bare ? undefined : "solar:stopwatch-linear"}
      title={bare ? undefined : "Latency and price"}
      sx={bare ? { pt: 1.5 } : undefined}
    >
      {sharedN != null && (
        <Typography
          data-testid="ops-latency-n"
          typography="s2"
          color="text.secondary"
          sx={{ mb: 1 }}
        >
          {`n = ${sharedN}`}
        </Typography>
      )}
      {phone ? (
        <OpsRunCards runs={analysis.runs} colors={colors} figures={figures} />
      ) : (
        <TableContainer>
          <Table
            size="small"
            sx={{
              ...opsTableSx,
              ...(showLatencyDifference ? { minWidth: 760 } : {}),
            }}
            aria-label="Latency and price by run"
          >
            <colgroup>
              <col style={{ width: METRIC_COLS[0] }} />
              {figures.map(({ label }) => (
                <col key={label} />
              ))}
            </colgroup>
            <TableHead>
              <TableRow>
                <TableCell>Run</TableCell>
                {figures.map(({ label, hint }) => (
                  <TableCell key={label} align="right">
                    {hint ? <HeaderLabel text={label} hint={hint} /> : label}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {analysis.runs.map((run) => (
                <TableRow key={run.run_id}>
                  <TableCell>
                    <RunCell
                      run={run}
                      color={colors?.[run.run_id]}
                      name={summaryRunName(run)}
                    />
                  </TableCell>
                  {figures.map(({ label, value, extra }) => (
                    <TableCell key={label} align="right" sx={tabular}>
                      <Stack alignItems="flex-end">
                        {value(run)}
                        {extra?.(run)}
                      </Stack>
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {showLatencyHistogram ? (
        <Box sx={{ mt: 2, pt: 1.5, borderTop: 1, borderColor: "divider" }}>
          <Typography
            typography="s2"
            fontWeight={600}
            color="text.secondary"
            sx={{ mb: 0.5 }}
          >
            Latency per row
          </Typography>
          <MiniHistogram
            histogram={latencyHistogram}
            runs={latencyRuns}
            colors={colors}
            formatX={(v) => `${(v / 1000).toFixed(1)} s`}
          />
        </Box>
      ) : latencyRuns.length > 0 ? (
        <Typography typography="s2" color="text.secondary" sx={{ mt: 2 }}>
          Latency spread not recorded
        </Typography>
      ) : null}
    </AnalysisCard>
  );
}

OpsCard.propTypes = {
  analysis: PropTypes.object.isRequired,
  colors: PropTypes.object,
  baselineId: PropTypes.string,
  baselineLabel: PropTypes.string,
  bare: PropTypes.bool,
};

/**
 * Agent card (PRODUCT-SPEC §3.13 M8.3, agent runs in view): steps, tool
 * calls, tool error rate and LLM calls per run; the Tool usage table ranked
 * by error rate (`lookup_order` errors → rows with tool errors); and "Rows
 * where #4A took more steps than #3A (n)".
 */
export function AgentCard({
  analysis,
  colors,
  baselineId,
  baselineLabel,
  links,
  bare = false,
}) {
  const agents = analysis.agent ?? [];
  if (!agents.length) return null;
  const runById = Object.fromEntries(analysis.runs.map((r) => [r.run_id, r]));
  const steps = analysis.metrics.find((m) => m.key === "agent:steps");
  const toolNames = [
    ...new Set(agents.flatMap((a) => a.tools.map((t) => t.tool))),
  ];
  const toolOf = (a, name) => a.tools.find((t) => t.tool === name);
  const worstRate = (name) =>
    Math.max(0, ...agents.map((a) => toolOf(a, name)?.error_rate ?? 0));
  const tools = toolNames
    .sort((x, y) => worstRate(y) - worstRate(x) || x.localeCompare(y))
    .slice(0, 8);
  const pct1 = (v) => (v == null ? "—" : `${(v * 100).toFixed(1)}%`);
  const candidate = agents.find(
    (a) => a.run_id !== baselineId && a.more_steps_than_baseline != null,
  );

  return (
    <AnalysisCard
      id="metric-agent"
      icon={bare ? undefined : "solar:bot-linear"}
      title={bare ? undefined : "Agent"}
      sx={bare ? { pt: 1.5 } : undefined}
    >
      <Table size="small" sx={tableSx}>
        <TableHead>
          <TableRow>
            <TableCell>Run</TableCell>
            <TableCell align="right">Avg steps</TableCell>
            <TableCell align="right">Max</TableCell>
            <TableCell align="right">Tool calls / row</TableCell>
            <TableCell align="right">Tool error rate</TableCell>
            <TableCell align="right">LLM calls / row</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {agents.map((a) => {
            const run = runById[a.run_id];
            const v = steps?.vs_baseline.find((x) => x.run_id === a.run_id);
            return (
              <TableRow key={a.run_id}>
                <TableCell>
                  <RunCell run={run} color={colors?.[a.run_id]} />
                </TableCell>
                <TableCell align="right" sx={tabular}>
                  <Stack alignItems="flex-end">
                    {a.avg_steps ?? "—"}
                    {v && a.run_id !== baselineId && (
                      <DeltaBadge
                        def={steps}
                        delta={v.delta}
                        ci95={v.ci95}
                        significant={v.significant}
                        n={v.n_shared}
                        vsLabel={baselineLabel}
                        typography="s3"
                      />
                    )}
                  </Stack>
                </TableCell>
                <TableCell align="right" sx={tabular}>
                  {a.max_steps ?? "—"}
                </TableCell>
                <TableCell align="right" sx={tabular}>
                  {a.avg_tool_calls ?? "—"}
                </TableCell>
                <TableCell align="right" sx={tabular}>
                  {a.rows_with_tool_errors > 0 ? (
                    <CustomTooltip
                      show
                      size="small"
                      placement="top"
                      arrow
                      title={`${a.rows_with_tool_errors} rows had a tool error. Open them.`}
                    >
                      <Link
                        component={RouterLink}
                        to={links.toolErrors(a.run_id)}
                        underline="hover"
                        color="error.main"
                        sx={{ fontWeight: 600 }}
                      >
                        {pct1(a.tool_error_rate)}
                      </Link>
                    </CustomTooltip>
                  ) : (
                    pct1(a.tool_error_rate)
                  )}
                </TableCell>
                <TableCell align="right" sx={tabular}>
                  {a.avg_llm_calls ?? "—"}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ mt: 1.5, mb: 0.5 }}
      >
        Tool usage
      </Typography>
      <Table size="small" sx={tableSx}>
        <TableHead>
          <TableRow>
            <TableCell>Tool</TableCell>
            {agents.map((a) => (
              <React.Fragment key={a.run_id}>
                <TableCell align="right">
                  {runById[a.run_id]?.label} calls / row
                </TableCell>
                <TableCell align="right">
                  {runById[a.run_id]?.label} errors
                </TableCell>
              </React.Fragment>
            ))}
            <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
              p50
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {tools.map((name) => (
            <TableRow key={name}>
              <TableCell sx={{ fontFamily: "monospace", fontSize: 11 }}>
                {name}
              </TableCell>
              {agents.map((a) => {
                const t = toolOf(a, name);
                const bad = (t?.error_rate ?? 0) > 0;
                return (
                  <React.Fragment key={a.run_id}>
                    <TableCell align="right" sx={tabular}>
                      {t ? t.calls_per_row : "—"}
                    </TableCell>
                    <TableCell align="right" sx={tabular}>
                      {!t ? (
                        "—"
                      ) : bad ? (
                        <CustomTooltip
                          show
                          size="small"
                          placement="top"
                          arrow
                          title={`${t.errors} of ${t.calls} ${name} calls failed on ${runById[a.run_id]?.label}. Open rows with tool errors.`}
                        >
                          <Link
                            component={RouterLink}
                            to={links.toolErrors(a.run_id, name)}
                            underline="hover"
                            color="error.main"
                            sx={{ fontWeight: 600 }}
                          >
                            {pct1(t.error_rate)}
                          </Link>
                        </CustomTooltip>
                      ) : (
                        <Box component="span" sx={{ color: "text.disabled" }}>
                          0%
                        </Box>
                      )}
                    </TableCell>
                  </React.Fragment>
                );
              })}
              <TableCell
                align="right"
                sx={{ ...tabular, whiteSpace: "nowrap" }}
              >
                {(() => {
                  const ms = agents
                    .map((a) => toolOf(a, name)?.p50_ms)
                    .filter((x) => x != null);
                  return ms.length ? `${Math.round(Math.max(...ms))} ms` : "—";
                })()}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {candidate && candidate.more_steps_than_baseline > 0 && (
        <Typography typography="s2" color="text.secondary" sx={{ mt: 1 }}>
          Rows where {runById[candidate.run_id]?.label} took more steps than{" "}
          {baselineLabel}:{" "}
          <Link
            component={RouterLink}
            to={links.moreSteps(candidate.run_id)}
            underline="hover"
            sx={{ fontWeight: 600 }}
          >
            {candidate.more_steps_than_baseline}
          </Link>
        </Typography>
      )}
    </AnalysisCard>
  );
}

AgentCard.propTypes = {
  analysis: PropTypes.object.isRequired,
  colors: PropTypes.object,
  baselineId: PropTypes.string,
  baselineLabel: PropTypes.string,
  links: PropTypes.object.isRequired,
  bare: PropTypes.bool,
};
