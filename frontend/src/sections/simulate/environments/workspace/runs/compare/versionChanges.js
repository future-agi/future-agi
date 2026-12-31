const sameVersion = (one, other) =>
  one?.id && other?.id ? one.id === other.id : one?.label === other?.label;

const changeOf = (from, to) =>
  sameVersion(from, to)
    ? null
    : {
        from: from?.label ?? null,
        to: to?.label ?? null,
        fromId: from?.id,
        toId: to?.id,
      };

/**
 * The compared runs that used another environment or scenario version than the
 * baseline, and which. Two runs differ only if one of them differs from the
 * baseline, so an empty list means every run used the same versions. A run
 * from before versioning says nothing about its versions and is left out.
 * @param {Object[]} runs  Compared runs, as `mapCompareRun` maps them.
 */
export function versionChanges(runs) {
  const baseline = runs.find((run) => run.isBaseline) ?? runs[0];
  if (!baseline) return [];
  return runs
    .filter((run) => run !== baseline)
    .map((run) => {
      const change = (key) =>
        run[key] && baseline[key] ? changeOf(baseline[key], run[key]) : null;
      return {
        run,
        environment: change("environmentVersion"),
        scenarios: change("suiteVersion"),
      };
    })
    .filter((one) => one.environment || one.scenarios);
}
