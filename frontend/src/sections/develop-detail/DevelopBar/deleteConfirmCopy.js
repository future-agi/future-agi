import { fmtCount } from "src/sections/common/format/fmt";
import { datasetDeleteDependencies } from "src/sections/develop/datasetList";

/**
 * Delete confirm copy: title names the object, body states what else goes,
 * typed confirm only when experiments use the dataset.
 */
export function deleteConfirmCopy(items) {
  const list = items ?? [];
  const experiments = list.reduce(
    (n, d) => n + (Number(d.numberOfExperiments) || 0),
    0,
  );
  const versions = list.reduce(
    (n, d) => n + (Number(d.latest_version?.number) || 0),
    0,
  );
  const names = list.map((d) => d.name);
  const confirmLabel = list.length > 1 ? `Delete ${list.length}` : "Delete";
  if (experiments > 0) {
    return {
      title:
        list.length === 1
          ? `Can't delete "${list[0].name}"`
          : `Can't delete ${fmtCount(list.length, "dataset")}`,
      body: `${list.length === 1 ? "This dataset is" : "These datasets are"} used by ${fmtCount(experiments, "experiment")}. Delete ${experiments === 1 ? "that experiment" : "those experiments"} first, then delete the ${list.length === 1 ? "dataset" : "datasets"}.`,
      typedConfirm: undefined,
      confirmLabel,
      blocked: true,
      names,
    };
  }
  const title =
    list.length === 1
      ? `Delete "${list[0].name}"?`
      : `Delete ${fmtCount(list.length, "dataset")}?`;
  const body = versions
    ? `This also removes ${fmtCount(versions, "version")}.`
    : "This action cannot be undone.";
  return {
    title,
    body,
    typedConfirm: undefined,
    confirmLabel,
    blocked: false,
    names,
  };
}

function joinList(parts) {
  if (parts.length <= 1) return parts[0] || "";
  if (parts.length === 2) return `${parts[0]} and ${parts[1]}`;
  return `${parts.slice(0, -1).join(", ")}, and ${parts[parts.length - 1]}`;
}

/**
 * Dependency-aware delete confirm copy for the dataset detail header:
 * surfaces verified experiments, versions, leaderboards, and stored results,
 * and shows an honest impact warning whenever downstream counts are unknown.
 */
export function deleteConfirmCopyWithDependencies(items, options = {}) {
  const list = items ?? [];
  const dependencies = datasetDeleteDependencies(list, options);
  const { experiments, versions, derivedDatasets, leaderboards, results } =
    dependencies;
  const names = list.map((d) => d.name);
  const confirmLabel = list.length > 1 ? `Delete ${list.length}` : "Delete";
  const single = list.length === 1;
  const leaderboardCount = leaderboards ?? 0;
  const resultCount = results ?? 0;
  const hasLeaderboardOrResults = leaderboardCount > 0 || resultCount > 0;
  const hasUnknownDownstream = leaderboards === null || results === null;
  const unknownDownstreamWarning = `Deleting ${single ? "this dataset" : "these datasets"} may stop linked leaderboards or stored results from working. Export the ${single ? "dataset" : "datasets"} first to keep a backup.`;
  const downstreamParts = [
    leaderboardCount > 0 ? fmtCount(leaderboardCount, "leaderboard") : null,
    resultCount > 0 ? fmtCount(resultCount, "stored result") : null,
  ].filter(Boolean);
  const downstreamSentence = hasLeaderboardOrResults
    ? `Deleting ${single ? "this dataset" : "these datasets"} will stop ${joinList(downstreamParts)} from working. Export the ${single ? "dataset" : "datasets"} or results first to keep a backup.`
    : options.includeUnknownDownstreamWarning && hasUnknownDownstream
      ? unknownDownstreamWarning
      : "";

  if (experiments > 0) {
    const baseBlocked = `${single ? "This dataset is" : "These datasets are"} used by ${fmtCount(experiments, "experiment")}. Delete ${experiments === 1 ? "that experiment" : "those experiments"} first, then delete the ${single ? "dataset" : "datasets"}.`;
    return {
      title: single
        ? `Can't delete "${list[0].name}"`
        : `Can't delete ${fmtCount(list.length, "dataset")}`,
      body: downstreamSentence
        ? `${baseBlocked} ${downstreamSentence}`
        : baseBlocked,
      typedConfirm: undefined,
      confirmLabel,
      blocked: true,
      names,
      dependencies,
      hasUnknownDownstream,
      unknownDownstreamWarning,
      exportRecommended: true,
    };
  }
  const title = single
    ? `Delete "${list[0].name}"?`
    : `Delete ${fmtCount(list.length, "dataset")}?`;
  const removedParts = [
    versions > 0 ? fmtCount(versions, "version") : null,
    leaderboardCount > 0 ? fmtCount(leaderboardCount, "leaderboard") : null,
    resultCount > 0 ? fmtCount(resultCount, "stored result") : null,
  ].filter(Boolean);
  const body = hasLeaderboardOrResults
    ? `This also affects ${joinList(removedParts)}. Affected leaderboards and stored results will stop working. Export before deleting to keep a copy. This action cannot be undone.`
    : versions
      ? options.includeUnknownDownstreamWarning && hasUnknownDownstream
        ? `This also removes ${fmtCount(versions, "version")}. ${unknownDownstreamWarning} This action cannot be undone.`
        : `This also removes ${fmtCount(versions, "version")}.`
      : options.includeUnknownDownstreamWarning && hasUnknownDownstream
        ? `${unknownDownstreamWarning} This action cannot be undone.`
        : "This action cannot be undone.";
  return {
    title,
    body,
    typedConfirm: undefined,
    confirmLabel,
    blocked: false,
    names,
    dependencies,
    hasUnknownDownstream,
    unknownDownstreamWarning,
    exportRecommended:
      hasLeaderboardOrResults ||
      hasUnknownDownstream ||
      versions > 0 ||
      derivedDatasets > 0,
  };
}
