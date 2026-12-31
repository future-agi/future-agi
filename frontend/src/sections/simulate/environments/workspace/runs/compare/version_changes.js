/**
 * The compared runs pinned to another environment or scenario version than the
 * baseline, and which pieces differ. Versions are told apart by id. A run from
 * before versioning doesn't say what it used, so nothing is claimed about it.
 * @param {Object[]} runs  Compared runs, as `mapCompareRun` maps them.
 * @returns {{ run: Object, baseline: Object, changes: { piece: "environment" | "suite", from: Object, to: Object }[] }[]}
 */
export function versionChanges(runs) {
  const baseline = runs.find((run) => run.isBaseline) ?? runs[0];
  return runs
    .filter((run) => run !== baseline)
    .map((run) => ({
      run,
      baseline,
      changes: [
        {
          piece: "environment",
          from: baseline.environmentVersion,
          to: run.environmentVersion,
        },
        { piece: "suite", from: baseline.suiteVersion, to: run.suiteVersion },
      ].filter(({ from, to }) => from?.id && to?.id && from.id !== to.id),
    }))
    .filter(({ changes }) => changes.length > 0);
}
