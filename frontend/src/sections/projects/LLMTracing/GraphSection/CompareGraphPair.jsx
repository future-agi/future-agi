import React from "react";
import PropTypes from "prop-types";
import { useTheme } from "@mui/material/styles";
import PrimaryGraph from "./PrimaryGraph";

/**
 * Renders the primary observe metrics graph and, when compare mode is active,
 * a companion compare graph with its own date range and filter controls.
 * Shared by Sessions and Users observe views so toggling Compare graph in the
 * Display panel produces a live side-by-side comparison.
 *
 * `primaryFilters` and `compareFilters` are the pages' whole filter lists, the
 * panel's filters included, so only they go to the graphs. The `*ExtraFilters`
 * props only say whether a graph has panel filters of its own.
 */
const CompareGraphPair = ({
  showCompare = false,
  observeId,
  graphEndpoint,
  defaultMetric = "latency",
  primaryGraphLabel,
  compareGraphLabel = "Compare Graph",
  trafficLabel,
  primaryFilters,
  primaryExtraFilters,
  primaryDateFilter,
  onPrimaryDateFilterChange,
  compareFilters,
  compareExtraFilters,
  compareDateFilter,
  onCompareDateFilterChange,
  onCompareFilterToggle,
  hasEvalFilter = false,
  // The topic the list is narrowed to: both graphs are of its rows.
  topic,
}) => {
  const theme = useTheme();

  return (
    <>
      <PrimaryGraph
        filters={primaryFilters}
        dateFilter={primaryDateFilter}
        setDateFilter={onPrimaryDateFilterChange}
        showDateFilter={showCompare}
        observeIdOverride={observeId}
        graphEndpoint={graphEndpoint}
        defaultMetric={defaultMetric}
        graphLabel={primaryGraphLabel}
        trafficLabel={trafficLabel}
        hasEvalFilter={hasEvalFilter}
        topic={topic}
        onFilterToggle={
          showCompare ? (e) => onCompareFilterToggle?.(e, "primary") : undefined
        }
        hasActiveFilter={showCompare && (primaryExtraFilters?.length ?? 0) > 0}
      />
      {showCompare && (
        <PrimaryGraph
          filters={compareFilters}
          dateFilter={compareDateFilter}
          setDateFilter={onCompareDateFilterChange}
          showDateFilter
          observeIdOverride={observeId}
          graphEndpoint={graphEndpoint}
          defaultMetric={defaultMetric}
          graphLabel={compareGraphLabel}
          trafficLabel={trafficLabel}
          hasEvalFilter={hasEvalFilter}
          topic={topic}
          onFilterToggle={(e) => onCompareFilterToggle?.(e, "compare")}
          hasActiveFilter={(compareExtraFilters?.length ?? 0) > 0}
          lineColorOverride={
            theme.palette.mode === "dark"
              ? "rgba(245, 166, 147, 0.85)"
              : "rgba(230, 120, 100, 0.70)"
          }
          barColorOverride={
            theme.palette.mode === "dark"
              ? "rgba(220, 160, 130, 0.30)"
              : "rgba(230, 170, 147, 0.25)"
          }
        />
      )}
    </>
  );
};

CompareGraphPair.propTypes = {
  showCompare: PropTypes.bool,
  observeId: PropTypes.string,
  graphEndpoint: PropTypes.string,
  defaultMetric: PropTypes.string,
  primaryGraphLabel: PropTypes.string,
  compareGraphLabel: PropTypes.string,
  trafficLabel: PropTypes.string,
  primaryFilters: PropTypes.array,
  primaryExtraFilters: PropTypes.array,
  primaryDateFilter: PropTypes.object,
  onPrimaryDateFilterChange: PropTypes.func,
  compareFilters: PropTypes.array,
  compareExtraFilters: PropTypes.array,
  compareDateFilter: PropTypes.object,
  onCompareDateFilterChange: PropTypes.func,
  onCompareFilterToggle: PropTypes.func,
  hasEvalFilter: PropTypes.bool,
  topic: PropTypes.string,
};

export default CompareGraphPair;
