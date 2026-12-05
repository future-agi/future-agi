export interface ProjectRow {
  project_id?: string | null;
  project?: string | null;
  last_seen?: string | null;
}

export interface ProjectGroup<T extends ProjectRow> {
  key: string;
  label: string;
  rows: T[];
}

export const NO_PROJECT_LABEL = "No project";

const seenAt = (row: ProjectRow) => {
  const t = row.last_seen ? Date.parse(row.last_seen) : NaN;
  return Number.isNaN(t) ? 0 : t;
};

/**
 * Groups one page of feed rows by project. Groups run newest-first by their
 * latest `last_seen`; rows keep the order the server sorted them in.
 */
export function groupRowsByProject<T extends ProjectRow>(
  rows: T[],
): ProjectGroup<T>[] {
  const groups = new Map<string, ProjectGroup<T> & { newest: number }>();
  rows.forEach((row) => {
    const key = row.project_id ?? "";
    let group = groups.get(key);
    if (!group) {
      group = {
        key,
        label: row.project || NO_PROJECT_LABEL,
        rows: [],
        newest: 0,
      };
      groups.set(key, group);
    }
    group.rows.push(row);
    group.newest = Math.max(group.newest, seenAt(row));
  });
  // Array.prototype.sort is stable, so ties keep first-seen order.
  return [...groups.values()]
    .sort((a, b) => b.newest - a.newest)
    .map(({ key, label, rows: groupRows }) => ({
      key,
      label,
      rows: groupRows,
    }));
}
