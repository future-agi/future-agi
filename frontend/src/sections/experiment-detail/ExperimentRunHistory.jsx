import { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useSearchParams } from "react-router-dom";
import { MAX_COMPARE_RUNS, parseRunsParam } from "./results/useResultsUrlState";
import {
  COMPARE_CHECK_FAILED,
  comparisonKeyOf,
  groupUnnamed,
  inOneComparisonGroup,
  setUpsDifferLine,
} from "./matrix/comparableRuns";

/** The catalog is newest first; only the server can prove plan compatibility. */
export function useExperimentRunHistory(runs = [], { forMatrix = false } = {}) {
  const [params, setParams] = useSearchParams();
  const groups = useMemo(() => {
    const byPlan = new Map();
    const result = [];
    runs.forEach((run) => {
      // Older cached catalogs did not include this field. Preserve their
      // existing behavior; an explicitly unavailable plan (null) stands alone.
      // The Matrix and the lineage ribbon group runs by the same key.
      const key = comparisonKeyOf(run);
      let group = byPlan.get(key);
      if (!group || group.length === MAX_COMPARE_RUNS) {
        group = [];
        byPlan.set(key, group);
        result.push(group);
      }
      group.push(run);
    });
    return result;
  }, [runs]);
  const requested = params.get("history") ?? params.get("run");
  // A Matrix default needs a peer. If there isn't one, prefer a readable
  // run so the empty view can explain which runs don't line up.
  const matrixDefault = forMatrix
    ? groups.find((group) => group.length > 1) ??
      groups.find((group) => group[0].comparison_group !== null)
    : null;
  const selected =
    groups.find((group) => group.some((run) => run.run_id === requested)) ??
    matrixDefault ??
    groups[0];
  const select = (runId) =>
    setParams((previous) => {
      const next = new URLSearchParams(previous);
      next.set("history", runId);
      // These selections may name runs/examples/evaluators from the old plan.
      [
        "runs",
        "baseline",
        "cand",
        "row",
        "run",
        "vs",
        "trial",
        "filters",
        "bmetric",
        "wmetric",
      ].forEach((key) => next.delete(key));
      return next;
    });
  return { groups, runs: selected ?? [], select };
}

/**
 * The runs the Data tab compares: the runs a link names (`runs=`, as a
 * dataset row's Compare side by side opens), in the link's order and only
 * those in this experiment's catalog, else the Run history group. `linked`
 * is null when the link names no runs. The results read lines up only runs
 * of one comparison group, so named runs the catalog puts in more than one,
 * or whose group it does not name, are never read together: `linked` stays
 * null, the Run history group is compared, and `apart` holds the named runs
 * so the page can say why. The
 * page header reads the same answer while the Data tab is open.
 */
export function useExperimentComparison(catalog, historyOptions) {
  const history = useExperimentRunHistory(catalog, historyOptions);
  const [params] = useSearchParams();
  const requested = params.get("runs");
  const focusedRun = params.get("run");
  const explicitBaseline = params.get("baseline");
  const named = useMemo(() => {
    const ids = parseRunsParam(requested);
    if (!ids.length) return null;
    const known = catalog ?? [];
    return ids
      .map((id) => known.find((run) => run.run_id === id))
      .filter(Boolean);
  }, [catalog, requested]);
  const apart = named && !inOneComparisonGroup(named) ? named : null;
  const linked = apart ? null : named;
  // After a refused link, a Run history group that is unproven too (records
  // without comparison_group) is read by its newest run alone, so the
  // refused runs are never read together.
  const fallback =
    apart && !inOneComparisonGroup(history.runs)
      ? history.runs.slice(0, 1)
      : history.runs;
  // When opening a multi-run experiment focused on a specific `?run=<id>`
  // (e.g. Leaderboard "Open full results") without an explicit `runs=` or
  // `baseline=`, place the focused run first so it leads the view.
  const orderedFallback = useMemo(() => {
    if (!focusedRun || explicitBaseline || fallback.length < 2) return fallback;
    const idx = fallback.findIndex((run) => run.run_id === focusedRun);
    if (idx <= 0) return fallback;
    return [
      fallback[idx],
      ...fallback.slice(0, idx),
      ...fallback.slice(idx + 1),
    ];
  }, [fallback, focusedRun, explicitBaseline]);
  return { history, runs: linked ?? orderedFallback, linked, apart };
}

// A null group means the server cannot read even that run on its own.
// Older records with an absent field retain their existing behavior.
export const matrixHistoryRuns = (history) =>
  history.runs.filter((run) => run.comparison_group !== null);

const runName = (run) =>
  run.label || run.name || (run.ordinal ? `#${run.ordinal}` : run.run_id);

export default function ExperimentRunHistory({
  history,
  selectedRuns,
  apartRuns,
}) {
  if (history.groups.length < 2 && !selectedRuns && !apartRuns) return null;
  return (
    <Box sx={{ px: 2, py: 1 }}>
      <Box component="label">
        Run history{" "}
        <select
          aria-label="Run history"
          value={selectedRuns ? "selected" : history.runs[0]?.run_id ?? ""}
          onChange={(event) => history.select(event.target.value)}
        >
          {selectedRuns && (
            <option value="selected" disabled>
              Selected runs ({selectedRuns.length})
            </option>
          )}
          {history.groups.map((group) => (
            <option key={group[0].run_id} value={group[0].run_id}>
              {group.length === 1 ? "Run " : "Runs "}
              {group.map(runName).join(", ")}
            </option>
          ))}
        </select>
      </Box>
      <Typography variant="body2" color="text.secondary">
        {apartRuns
          ? groupUnnamed(apartRuns)
            ? COMPARE_CHECK_FAILED
            : setUpsDifferLine(apartRuns.map(runName))
          : selectedRuns
            ? "Showing the runs selected in the link. Choose a history group to change the comparison."
            : "Showing up to eight runs with the same immutable examples, trials and evaluators. Earlier runs remain available in Run history."}
      </Typography>
    </Box>
  );
}

ExperimentRunHistory.propTypes = {
  selectedRuns: PropTypes.arrayOf(PropTypes.object),
  apartRuns: PropTypes.arrayOf(PropTypes.object),
  history: PropTypes.shape({
    groups: PropTypes.arrayOf(PropTypes.arrayOf(PropTypes.object)).isRequired,
    runs: PropTypes.arrayOf(PropTypes.object).isRequired,
    select: PropTypes.func.isRequired,
  }).isRequired,
};
