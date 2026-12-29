import React from "react";
import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import MetricHeader from "src/sections/common/Metrics/MetricHeader";
import { formatValue } from "src/sections/common/Metrics/metricFormat";
import {
  fmtCompareLatency,
  fmtCompareUsd,
} from "src/sections/common/format/fmt";
import { naNoteOf } from "src/sections/common/Runs/scoreStatus";
import { isTimeDef, secondsAggregate } from "../boardEntryLabel";
import { ruleLabelOf } from "../resultsColumns";
import {
  countsLine,
  evaluatorScopeFor,
  useCompareSummary,
} from "../../compareSummary";

/**
 * IT-R4 G3 (P1): the results grid's metric column header. The same
 * MetricHeader as `ResultMetricColumnHeader` plus the delta's basis
 * (`on 9 shared`) when the shared rows are not both runs' own rows.
 */
const MetricValue = (props) => (
  <MetricHeader
    def={props.def}
    run={props.run}
    color={props.color}
    aggregate={
      props.runMeanText
        ? { value: props.runMeanText, agg: "avg" }
        : props.seconds
          ? secondsAggregate(props.def, props.aggregate)
          : props.aggregate
    }
    formatAggregate={props.formatAggregate}
    isBaseline={props.isBaseline}
    partial={props.partial}
    movement={props.movement}
    delta={props.delta}
    basis={props.basis ?? undefined}
    onMovement={props.onMovement}
    note={props.versionNote ?? naNoteOf(props.counts) ?? undefined}
    ruleLabel={props.ruleLabel ?? undefined}
  />
);

function formatCompareAggregate(def, value, options) {
  if (options?.agg !== "na_rate" && options?.agg !== "pass_rate") {
    if (def?.output_type === "usd") return fmtCompareUsd(value);
    if (isTimeDef(def)) return fmtCompareLatency(value);
  }
  return formatValue(def, value, options);
}

const ResultMetricHeader = (props) => {
  // A board's run mean matches its drawer. Other time aggregates keep
  // their selected statistic and are shown in seconds.
  const seconds = Boolean(props.context?.rowsFromOne) && isTimeDef(props.def);
  const agg = props.aggregate?.agg;
  const timeLabel = props.runMeanText
    ? "Run mean"
    : seconds && Number.isFinite(props.aggregate?.value)
      ? ruleLabelOf(
          props.aggregate.reducer ?? (agg === "p50" ? "median" : agg),
          props.def?.trials_k,
        )
      : null;
  const pageCompare = useCompareSummary();
  // The label follows the actual aggregate, not the metric's name or unit.
  const timeRule =
    pageCompare && !seconds && isTimeDef(props.def)
      ? { avg: "Mean", p50: "Median (p50)", median: "Median (p50)" }[
          props.aggregate?.agg
        ]
      : null;
  const evaluator = props.isBaseline
    ? null
    : evaluatorScopeFor(pageCompare?.summary, props.def, props.run);
  const oneLine = countsLine(evaluator?.counts);
  const movement = pageCompare
    ? evaluator
      ? {
          ...evaluator.counts,
          active: pageCompare.activeEvaluatorMovement?.(evaluator),
        }
      : undefined
    : props.movement;
  const onMovement = pageCompare
    ? evaluator && pageCompare.showEvaluatorRows
      ? (dir) => pageCompare.showEvaluatorRows(evaluator, dir)
      : undefined
    : props.onMovement;
  return (
    <Stack sx={{ width: "100%", minWidth: 0 }}>
      <MetricValue
        {...props}
        seconds={seconds}
        formatAggregate={
          pageCompare && !seconds
            ? formatCompareAggregate
            : props.formatAggregate
        }
        ruleLabel={timeRule ?? props.ruleLabel}
        movement={movement}
        onMovement={onMovement}
      />
      {seconds && timeLabel && (
        <Typography typography="s3" color="text.secondary" sx={{ pb: 0.75 }}>
          {timeLabel}
        </Typography>
      )}
      {oneLine ? (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="result-baseline-counts"
          title={`${pageCompare.summary.pair}, ${evaluator.label}`}
          sx={{ whiteSpace: "normal", pb: 0.75 }}
        >
          {oneLine}
          {props.beforeHideEmpty && " · before hiding empty outputs"}
        </Typography>
      ) : null}
      {!pageCompare && !props.isBaseline && props.baselineCounts && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="result-baseline-counts"
          sx={{ whiteSpace: "normal", pb: 0.75 }}
        >
          {`${props.baselineCounts.improved} improved · ${props.baselineCounts.regressed} regressed · ${props.baselineCounts.unchanged} unchanged`}
          {props.baselineCounts.not_comparable > 0 &&
            ` · ${props.baselineCounts.not_comparable} not comparable`}
          {props.beforeHideEmpty && " · before hiding empty outputs"}
        </Typography>
      )}
    </Stack>
  );
};

ResultMetricHeader.propTypes = {
  def: PropTypes.object,
  run: PropTypes.object,
  color: PropTypes.object,
  aggregate: PropTypes.oneOfType([PropTypes.number, PropTypes.object]),
  formatAggregate: PropTypes.func,
  isBaseline: PropTypes.bool,
  partial: PropTypes.oneOfType([PropTypes.bool, PropTypes.object]),
  movement: PropTypes.object,
  delta: PropTypes.object,
  basis: PropTypes.object,
  onMovement: PropTypes.func,
  counts: PropTypes.object,
  baselineCounts: PropTypes.object,
  beforeHideEmpty: PropTypes.bool,
  versionNote: PropTypes.object,
  ruleLabel: PropTypes.string,
  runMeanText: PropTypes.string,
  // AG Grid's context (the results grid's): `rowsFromOne` on one
  // leaderboard run.
  context: PropTypes.object,
  seconds: PropTypes.bool,
};
MetricValue.propTypes = ResultMetricHeader.propTypes;

export default ResultMetricHeader;
