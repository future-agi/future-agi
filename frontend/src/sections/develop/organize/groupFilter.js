// Group by on the dataset list as DataTable groups (W9-SCOPE §5 A3): the
// query's groups become DataTable's `groups`, and `Show all 37` on a group
// larger than the page adds that group's value as a filter chip (one
// mechanism: the filter). Pure.
import { CONTRACT_TYPE } from "src/sections/common/ListFilter/listFilterModel";
import { folderCondition } from "./folderRailModel";

/** A group key back as the field's value (metadata numbers / booleans). */
function valueOf(field, key) {
  if (field?.type === "number") return Number(key);
  if (field?.type === "boolean") return key === "true";
  return key;
}

/**
 * The filter condition that keeps one group's datasets: `Owner is Asha
 * Rao`, `Tag is golden`, `Folder is support`, `Tag is empty` for the
 * `No tag` group.
 * @param {{id: string, type: string}} field  the Group by field
 * @param {{key: string}} group
 */
export function groupCondition(field, group) {
  const key = String(group?.key ?? "");
  // A folder group holds that folder's own datasets: `Folder is support`
  // (the rail's "is under" would add its subfolders).
  if (field?.type === "folder")
    return key
      ? {
          column_id: field.id,
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: key,
          },
        }
      : folderCondition("");
  const filterType = CONTRACT_TYPE[field?.type] ?? "categorical";
  if (key === "")
    return {
      column_id: field.id,
      filter_config: {
        filter_type: filterType,
        filter_op: "is_null",
        filter_value: null,
      },
    };
  if (filterType === "categorical")
    return {
      column_id: field.id,
      filter_config: {
        filter_type: "categorical",
        filter_op: "in",
        filter_value: [key],
      },
    };
  return {
    column_id: field.id,
    filter_config: {
      filter_type: filterType,
      filter_op: "equals",
      filter_value: valueOf(field, key),
    },
  };
}

const sameCondition = (a, b) =>
  a?.column_id === b?.column_id &&
  a?.filter_config?.filter_op === b?.filter_config?.filter_op &&
  JSON.stringify(a?.filter_config?.filter_value ?? null) ===
    JSON.stringify(b?.filter_config?.filter_value ?? null);

/**
 * Adds `group`'s condition to `filters` without accumulating duplicates.
 * For multivalued fields (`tag`, `agent`), preserves distinct predicates
 * (e.g. `tag=billing` when expanding group `qa`) and deduplicates exact
 * matches; for single-valued fields, replaces any previous condition on the
 * same field.
 */
export function withGroupCondition(filters, field, group) {
  const next = groupCondition(field, group);
  const list = filters ?? [];
  if (list.some((c) => sameCondition(c, next))) return list;
  if (field?.multi) return [...list, next];
  return [...list.filter((c) => c?.column_id !== field.id), next];
}

/**
 * The query's groups as DataTable groups: rows, and `onShowAll` on a group
 * that holds more datasets than it shows.
 * @param {{key, label, count, below_baseline, datasets}[]} groups
 * @param {{field: object, filters: object[], onFilters?: (next) => void,
 *   onShowAll?: (nextFilters, group) => void}} opts
 */
export function tableGroups(groups, { field, filters, onFilters, onShowAll }) {
  if (!Array.isArray(groups)) return undefined;
  return groups.map((g) => {
    const rows = g.datasets ?? [];
    const canShowAll =
      Boolean(field) && Boolean(onShowAll || onFilters) && g.count > rows.length;
    return {
      key: String(g.key),
      label: g.label,
      count: g.count,
      below_baseline: g.below_baseline ?? 0,
      rows,
      ...(canShowAll
        ? {
            onShowAll: () => {
              const nextFilters = withGroupCondition(filters, field, g);
              if (onShowAll) onShowAll(nextFilters, g);
              else onFilters(nextFilters);
            },
          }
        : {}),
    };
  });
}
