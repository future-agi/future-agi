import {
  modalityLabel,
  sourceLabel,
  tracingProjectLabel,
  usedInLabel,
} from "src/sections/common/agents/connectedAgentLabels";

export interface ConnectedAgentSortRow {
  id: string;
  name?: string | null;
  modality?: string | null;
  direction?: string | null;
  source?: string | null;
  latestLabel?: string | null;
  versionCount?: number | null;
  observeProject?: { id?: string | null; name?: string | null } | null;
  environments?: Array<{ id?: string; name?: string }> | null;
  environmentCount?: number | null;
  updatedAt?: string | null;
  createdAt?: string | null;
}

export interface SortEntry {
  id: string;
  desc?: boolean;
}

const compareStrings = (a: string, b: string): number =>
  a.localeCompare(b, undefined, { sensitivity: "base", numeric: true });

const compareNumbers = (a: number, b: number): number => a - b;

function compareNullable<V>(
  a: V | null,
  b: V | null,
  cmp: (x: V, y: V) => number,
  desc: boolean,
): number {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  const diff = cmp(a, b);
  return desc ? -diff : diff;
}

function parseTimestamp(value?: string | null): number | null {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

interface VersionKey {
  latest: number;
  count: number;
}

function parseVersionKey(row: ConnectedAgentSortRow): VersionKey | null {
  const count = typeof row.versionCount === "number" ? row.versionCount : 0;
  const label = row.latestLabel?.trim() ?? "";
  if (!label && count === 0) return null;
  const match = /^v(\d+(?:\.\d+)?)$/i.exec(label);
  const latest = match ? Number(match[1]) : count;
  return { latest, count };
}

function compareVersions(a: VersionKey, b: VersionKey): number {
  return compareNumbers(a.latest, b.latest) || compareNumbers(a.count, b.count);
}

interface UsedInKey {
  count: number;
  label: string;
}

function usedInKey(row: ConnectedAgentSortRow): UsedInKey {
  const count =
    typeof row.environmentCount === "number" ? row.environmentCount : 0;
  const { text } = usedInLabel({
    environments: row.environments,
    environmentCount: row.environmentCount,
  });
  return { count, label: typeof text === "string" ? text : "" };
}

function compareUsedIn(a: UsedInKey, b: UsedInKey): number {
  return (
    compareNumbers(a.count, b.count) ||
    (a.count === 1 ? compareStrings(a.label, b.label) : 0)
  );
}

function textOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function compareByColumn(
  a: ConnectedAgentSortRow,
  b: ConnectedAgentSortRow,
  columnId: string,
  desc: boolean,
): number {
  switch (columnId) {
    case "name":
      return compareNullable(
        textOrNull(a.name),
        textOrNull(b.name),
        compareStrings,
        desc,
      );
    case "modality":
      return compareNullable(
        a.modality
          ? textOrNull(
              modalityLabel({ modality: a.modality, direction: a.direction }),
            )
          : null,
        b.modality
          ? textOrNull(
              modalityLabel({ modality: b.modality, direction: b.direction }),
            )
          : null,
        compareStrings,
        desc,
      );
    case "source":
      return compareNullable(
        a.source ? textOrNull(sourceLabel(a.source)) : null,
        b.source ? textOrNull(sourceLabel(b.source)) : null,
        compareStrings,
        desc,
      );
    case "versions":
      return compareNullable(
        parseVersionKey(a),
        parseVersionKey(b),
        compareVersions,
        desc,
      );
    case "tracingProject": {
      const pa = tracingProjectLabel({
        observeProject: a.observeProject,
        source: a.source,
      });
      const pb = tracingProjectLabel({
        observeProject: b.observeProject,
        source: b.source,
      });
      return compareNullable(
        pa.empty ? null : textOrNull(pa.text),
        pb.empty ? null : textOrNull(pb.text),
        compareStrings,
        desc,
      );
    }
    case "usedIn":
      return compareNullable(
        usedInKey(a),
        usedInKey(b),
        compareUsedIn,
        desc,
      );
    case "updatedAt":
      return compareNullable(
        parseTimestamp(a.updatedAt),
        parseTimestamp(b.updatedAt),
        compareNumbers,
        desc,
      );
    case "createdAt":
      return compareNullable(
        parseTimestamp(a.createdAt),
        parseTimestamp(b.createdAt),
        compareNumbers,
        desc,
      );
    default:
      return 0;
  }
}

/**
 * Returns a stably sorted copy of `items` for the active DataTable sort model.
 * Unsorted (`sorting` empty) returns the original array reference unchanged.
 */
export function sortConnectedAgents<T extends ConnectedAgentSortRow>(
  items: readonly T[],
  sorting: readonly SortEntry[],
): T[] {
  const active = sorting[0];
  if (!active?.id) return items as T[];
  const desc = Boolean(active.desc);
  return [...items].sort((a, b) => compareByColumn(a, b, active.id, desc));
}
